"""Supplier order financial document parsing, storage and summary."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Iterable, Mapping
from urllib import parse as urllib_parse
from urllib import request as urllib_request
from uuid import uuid4
import xml.etree.ElementTree as ET

from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.contracts.cny_ledger import (
    CNY_DOCUMENT_STATUS_EXCLUDED,
    CNY_DOCUMENT_STATUS_POSTED,
    CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT,
)
from packages.contracts.supplier_financial_documents import (
    CUSTOMS_ANNEX_ITEMS_PARSER_VERSION,
    EXPENSE_CATEGORY_BORDER_EXPEDITION,
    EXPENSE_CATEGORY_BROKERAGE,
    EXPENSE_CATEGORY_COMPANY_COMMISSION,
    EXPENSE_CATEGORY_CUSTOMS_FEE_1010,
    EXPENSE_CATEGORY_CUSTOMS_PAYMENTS,
    EXPENSE_CATEGORY_DELIVERY,
    EXPENSE_CATEGORY_DOMESTIC_TRANSPORT,
    EXPENSE_CATEGORY_ECOLOGICAL_FEE,
    EXPENSE_CATEGORY_EXPORT_DOCS,
    EXPENSE_CATEGORY_BANK_TRANSFER_FEE,
    EXPENSE_CATEGORY_IMPORT_DUTY_2010,
    EXPENSE_CATEGORY_IMPORT_VAT_5010,
    EXPENSE_CATEGORY_INSURANCE,
    EXPENSE_CATEGORY_CURRENCY_CONTROL_FEE,
    EXPENSE_CATEGORY_CURRENCY_CONTROL_VAT,
    EXPENSE_CATEGORY_OTHER_BANK_FEE,
    EXPENSE_CATEGORY_PACKAGING,
    EXPENSE_CATEGORY_PERMISSION_DOCS,
    EXPENSE_LINE_STATUS_NEEDS_REVIEW,
    EXPENSE_LINE_STATUS_PARSED,
    EXPENSE_LINE_STATUS_POSSIBLE_NOT_INCLUDED,
    FINANCIAL_DOCUMENT_ALLOWED_EXTENSIONS,
    FINANCIAL_DOCUMENT_CONTENT_TYPE,
    FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
    FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED,
    FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW,
    FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED,
    FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR,
    FINANCIAL_DOCUMENT_PARSE_STATUSES,
    FINANCIAL_DOCUMENT_PARSER_VERSION,
    FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT,
    FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
    FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION,
    FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION,
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE,
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE,
    FINANCIAL_DOCUMENT_TYPE_PACKING_LIST,
    FX_RATE_SOURCE_CBR,
    FX_RATE_STATUS_MISSING,
    FX_RATE_STATUS_OK,
    FX_RATE_STATUS_PENDING,
)
from packages.contracts.supplier_shipments import TRADE_DOCUMENT_STATUS_ACTIVE

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.0001")
QUOTE_REQUIRED_AMOUNT_CATEGORIES = (EXPENSE_CATEGORY_DELIVERY, EXPENSE_CATEGORY_CUSTOMS_PAYMENTS)
QUOTE_LOGISTICS_COMPONENT_CATEGORIES = (
    EXPENSE_CATEGORY_DELIVERY,
    EXPENSE_CATEGORY_BROKERAGE,
    EXPENSE_CATEGORY_COMPANY_COMMISSION,
    EXPENSE_CATEGORY_INSURANCE,
)
QUOTE_CORE_AMOUNT_CATEGORIES = (
    EXPENSE_CATEGORY_DELIVERY,
    EXPENSE_CATEGORY_CUSTOMS_PAYMENTS,
    EXPENSE_CATEGORY_ECOLOGICAL_FEE,
    EXPENSE_CATEGORY_BROKERAGE,
    EXPENSE_CATEGORY_COMPANY_COMMISSION,
    EXPENSE_CATEGORY_INSURANCE,
)
QUOTE_AMOUNT_CATEGORY_BY_ROW = {
    1: EXPENSE_CATEGORY_DELIVERY,
    2: EXPENSE_CATEGORY_CUSTOMS_PAYMENTS,
    3: EXPENSE_CATEGORY_ECOLOGICAL_FEE,
    4: EXPENSE_CATEGORY_BROKERAGE,
    5: EXPENSE_CATEGORY_COMPANY_COMMISSION,
    6: EXPENSE_CATEGORY_INSURANCE,
}
QUOTE_AMOUNT_LABELS = (
    (EXPENSE_CATEGORY_DELIVERY, ("Стоимость доставки",)),
    (EXPENSE_CATEGORY_CUSTOMS_PAYMENTS, ("Таможенные платежи и сборы",)),
    (EXPENSE_CATEGORY_ECOLOGICAL_FEE, ("Экологический сбор",)),
    (EXPENSE_CATEGORY_BROKERAGE, ("Брокерские услуги",)),
    (EXPENSE_CATEGORY_COMPANY_COMMISSION, ("Комиссия компании",)),
    (EXPENSE_CATEGORY_INSURANCE, ("Страховая ставка", "Страхование")),
    (EXPENSE_CATEGORY_PERMISSION_DOCS, ("Оформление разрешительной документации",)),
    (EXPENSE_CATEGORY_PACKAGING, ("Стоимость дополнительной упаковки",)),
)
PCT_QUANT = Decimal("0.0001")
QUOTE_UNIT_ESTIMATOR_MISSING_WARNING = "Нет коэффициента шт/кг для оценки КП"
QUOTE_RATE_SANITY_MIN_RATIO = Decimal("0.50")
QUOTE_RATE_SANITY_MAX_RATIO = Decimal("1.50")
QUOTE_RATE_SANITY_MIN_ABSOLUTE = Decimal("20")
QUOTE_RATE_SANITY_MAX_ABSOLUTE = Decimal("250")
ORDER_MATCH_STATUS_MATCHED = "matched"
ORDER_MATCH_STATUS_PROBABLE_MATCH = "probable_match"
ORDER_MATCH_STATUS_NEEDS_REVIEW = "needs_review"
ORDER_MATCH_STATUS_MISMATCH = "mismatch"
ORDER_MATCH_DOCUMENT_TYPES = {
    FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT,
    FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION,
}
BANK_TRANSFER_CRITICAL_FIELDS = (
    "debit_account",
    "currency",
    "transfer_amount",
    "ordering_customer",
    "beneficiary_customer",
    "beneficiary_account",
    "payment_details",
    "contract_number",
    "contract_date",
    "charges_mode",
)
BANK_CONTROL_REFRESH_FIELDS = (
    "unique_contract_registration_number",
    "contract_number",
    "contract_date",
)
BANK_FEE_STATEMENT_PARSER_VERSION = "supplier_vtb_bank_fee_statement_parser_v2"
BANK_FEE_LOGICAL_GROUPING_VERSION = "payment_anchor_currency_v1"
PACKING_LIST_PARSER_VERSION = "supplier_packing_list_parser_v1"
BINARY_FINANCIAL_DOCUMENT_EXTENSIONS = {".xls", ".xlsx"}
BANK_FEE_CATEGORIES = {
    EXPENSE_CATEGORY_BANK_TRANSFER_FEE,
    EXPENSE_CATEGORY_CURRENCY_CONTROL_FEE,
    EXPENSE_CATEGORY_CURRENCY_CONTROL_VAT,
    EXPENSE_CATEGORY_OTHER_BANK_FEE,
}
BANK_FEE_CONFIDENCE_STRONG = "strong"
BANK_FEE_CONFIDENCE_PROBABLE = "probable"
BANK_FEE_CONFIDENCE_WEAK = "weak"
BANK_FEE_IMPORTABLE_CONFIDENCES = {BANK_FEE_CONFIDENCE_STRONG, BANK_FEE_CONFIDENCE_PROBABLE}
BANK_FEE_IMPORT_STATUS_CONFIRMED = "confirmed"
BANK_FEE_IMPORT_STATUS_CONFIRMED_PARTIAL = "confirmed_partial"
BANK_FEE_IMPORT_STATUS_LEGACY_PARTIAL_OR_COMPLETE = "confirmed_partial_or_complete"
BANK_FEE_IMPORT_COMPLETE_OPERATION_STATES = {"already_imported", "confirmed"}
BANK_FEE_IMPORT_BLOCKING_STATES = {
    "conflict",
    "error",
    "excluded",
    "mismatch",
    "needs_review",
    "new",
    "parse_error",
}
BANK_FEE_PREVIEW_TTL_SECONDS = 24 * 60 * 60
EXACT_COST_STATUS_OK = "ok"
EXACT_COST_STATUS_UNAVAILABLE = "unavailable"
EXACT_COST_STATUS_CNY_PAYMENT_PENDING = "cny_payment_cost_unavailable"
EXACT_COST_STATUS_CNY_LEDGER_MISSING = "cny_ledger_missing"
EXACT_COST_STATUS_QUANTITY_MISSING = "quantity_missing"
COST_AFFECTING_DOCUMENT_TYPES = {
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE,
    FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION,
    FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION,
    FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
}
FINANCIAL_READINESS_REQUIRED_DOCUMENT_TYPES = {
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE,
    FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION,
}
_CNY_INVOICE_CURRENCIES = {"CNY", "CNH", "RMB", "YUAN", "YUANS", "¥", "￥", "元"}


def build_supplier_payment_readiness(
    shipment: Mapping[str, Any],
    cny_documents: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Project one fail-closed supplier-payment contract for every UI surface."""

    invoice_total = _parse_decimal(
        shipment.get("invoice_amount_total")
        if shipment.get("invoice_amount_total") is not None
        else shipment.get("declared_invoice_total")
    )
    settlement = shipment.get("invoice_settlement")
    if settlement:
        invoice_total = _parse_decimal(settlement["net_before_payments_cny"])
    invoice_currency = str(shipment.get("currency") or "").strip().upper()
    posted_documents: list[dict[str, Any]] = []
    seen: set[str] = set()
    derived_paid = Decimal("0")
    allocation_invalid = False
    has_distributed_payment = False
    for raw in cny_documents:
        document = dict(raw)
        if str(document.get("document_type") or "") != CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT:
            continue
        if str(document.get("status") or document.get("parse_status") or "") not in {
            "posted",
            FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
            FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED,
        }:
            continue
        if "payment_counted" in document:
            has_distributed_payment = True
            if not document["payment_counted"]:
                allocation_invalid = True
                continue
        identity = str(document.get("document_id") or "").strip() or "sha256:" + hashlib.sha256(
            json.dumps(
                {
                    "sha": str(document.get("file_sha256") or ""),
                    "date": str(document.get("operation_date") or document.get("document_date") or ""),
                    "amount": str(document.get("cny_amount") or document.get("amount") or ""),
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        if identity in seen:
            continue
        seen.add(identity)
        posted_documents.append(document)
        from packages.application.cny_ledger import supplier_payment_allocation
        try:
            allocation = supplier_payment_allocation(document)
        except ValueError:
            allocation_invalid = True
            continue
        derived_paid += abs(
            _parse_decimal(allocation["settlement_cny"] if allocation else (document.get("cny_amount") or document.get("amount")))
            or Decimal("0")
        )

    header_paid = _parse_decimal(shipment.get("cny_paid_amount"))
    confirmed_paid = derived_paid if has_distributed_payment else max(Decimal("0"), header_paid or Decimal("0"), derived_paid)
    blockers: list[dict[str, str]] = []
    if allocation_invalid:
        blockers.append({"code": "supplier_payment_allocation_invalid", "reason_ru": "Не подтверждено распределение оплаты и переплаты поставщику."})
    covered_by_advance = bool(settlement and invoice_total == 0
                              and (_parse_decimal(settlement.get("supplier_advance_cny")) or 0) > 0)
    if invoice_total is None or (invoice_total <= 0 and not covered_by_advance):
        blockers.append(
            {"code": "invoice_total_missing", "reason_ru": "Не подтверждена сумма invoice."}
        )
    if invoice_currency not in _CNY_INVOICE_CURRENCIES:
        blockers.append(
            {
                "code": "invoice_currency_not_cny",
                "reason_ru": "Валюта invoice не подтверждена как CNY.",
            }
        )
    remaining = max((invoice_total or Decimal("0")) - confirmed_paid, Decimal("0"))
    overpaid = bool(invoice_total is not None and confirmed_paid > invoice_total)
    if overpaid:
        blockers.append(
            {
                "code": "supplier_payment_exceeds_invoice",
                "reason_ru": "Подтверждённая оплата превышает сумму invoice; требуется проверка.",
            }
        )
    complete = bool(not blockers and invoice_total is not None and confirmed_paid == invoice_total)
    status = (
        "full"
        if complete
        else "needs_review"
        if blockers
        else "partial"
        if confirmed_paid > Decimal("0")
        else "missing"
    )
    ratio = (
        min(Decimal("1"), confirmed_paid / invoice_total)
        if invoice_total is not None and invoice_total > Decimal("0")
        else Decimal("1") if covered_by_advance and complete else Decimal("0")
    )
    return {
        "status": status,
        "status_label_ru": {
            "full": "Оплачено полностью",
            "partial": "Оплачено частично",
            "missing": "Оплата не подтверждена",
            "needs_review": "Проверить оплату",
        }[status],
        "complete": complete,
        "invoice_total": _decimal_to_float(invoice_total),
        "confirmed_paid": _decimal_to_float(confirmed_paid),
        "remaining": _decimal_to_float(remaining),
        "currency": "CNY" if invoice_currency in _CNY_INVOICE_CURRENCIES else invoice_currency,
        "ratio": float(ratio),
        "confirmed_document_count": len(posted_documents),
        "confirmed_document_ids": [str(item.get("document_id") or "") for item in posted_documents],
        "blockers": blockers,
    }


def build_supplier_payment_fee_blocks(
    *,
    payment_readiness: Mapping[str, Any],
    payment_documents: Iterable[Mapping[str, Any]],
    financial_documents: Iterable[Mapping[str, Any]] = (),
    expense_lines: Iterable[Mapping[str, Any]] = (),
    bank_operation_assignments: Iterable[Mapping[str, Any]] = (),
    zero_fee_confirmations: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Project one fee block for every canonical actual supplier payment.

    Explicit bank-statement assignments remain the primary linkage.  A
    server-owned zero-fee confirmation may close only an existing payment,
    while old single-payment statements are accepted read-only only when the
    evidence is unique and unambiguous.
    """

    actual_payments: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in payment_documents:
        payment = dict(raw)
        if str(payment.get("document_type") or "") != CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT:
            continue
        if str(payment.get("status") or payment.get("parse_status") or "") not in {
            CNY_DOCUMENT_STATUS_POSTED,
            FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED,
            FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
        }:
            continue
        payment_id = str(payment.get("document_id") or "").strip()
        identity = payment_id or str(payment.get("natural_key") or payment.get("file_sha256") or "").strip()
        if not identity or identity in seen:
            continue
        seen.add(identity)
        actual_payments.append(payment)
    actual_payments.sort(
        key=lambda item: (
            str(item.get("operation_date") or item.get("document_date") or ""),
            str(item.get("operation_datetime") or ""),
            str(item.get("document_id") or ""),
        )
    )

    active_financial_documents = {
        str(item.get("document_id") or ""): dict(item)
        for item in financial_documents
        if str(item.get("document_id") or "")
        and str(item.get("parse_status") or "") != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
    }
    confirmed_financial_ids = {
        document_id
        for document_id, document in active_financial_documents.items()
        if str(document.get("parse_status") or "")
        in {FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED, FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED}
    }
    lines_by_document: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in expense_lines:
        line = dict(raw)
        document_id = str(line.get("financial_document_id") or "")
        if document_id in active_financial_documents:
            lines_by_document[document_id].append(line)

    confirmation_by_payment: dict[str, dict[str, Any]] = {}
    for raw in zero_fee_confirmations:
        confirmation = dict(raw)
        if str(confirmation.get("confirmation_type") or "zero_fee") != "zero_fee":
            continue
        if str(confirmation.get("status") or "active") != "active":
            continue
        payment_id = str(confirmation.get("payment_document_id") or "").strip()
        if payment_id:
            confirmation_by_payment[payment_id] = confirmation

    assignments_by_anchor: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    unanchored_assignments: list[dict[str, Any]] = []
    explicitly_assigned_financial_ids: set[str] = set()
    for raw in bank_operation_assignments:
        assignment = dict(raw)
        assignment_raw = _mapping_or_json(
            assignment.get("raw") or assignment.get("raw_json")
        )
        anchor_id = str(
            assignment.get("matched_anchor_document_id")
            or assignment_raw.get("matched_anchor_document_id")
            or ""
        ).strip()
        payload = {**assignment, **assignment_raw}
        # Older confirmed statement imports stored the matched confidence and
        # atomic fee amount in their typed row, rather than the flat projection.
        # Accept only the same persisted operation and payment anchor; a nested
        # confidence by itself must never turn ambiguous evidence into payment.
        row = _mapping_or_json(assignment_raw.get("row"))
        legacy_confidence = assignment_raw.get("match_confidence")
        operation_id = str(assignment.get("semantic_operation_id") or "")
        if (
            not payload.get("confidence")
            and assignment_raw.get("source") == "bank_fee_statement"
            and operation_id
            and assignment_raw.get("semantic_operation_id") == operation_id
            and row.get("semantic_operation_id") == operation_id
            and anchor_id
            and assignment_raw.get("matched_anchor_document_id") == anchor_id
            and row.get("matched_anchor_document_id") == anchor_id
            and legacy_confidence in {BANK_FEE_CONFIDENCE_STRONG, BANK_FEE_CONFIDENCE_PROBABLE}
            and row.get("confidence") == legacy_confidence
            and _parse_decimal(row.get("amount")) is not None
            and str(row.get("currency") or "").upper() in {"RUB", "CNY"}
            and (payload.get("amount") in (None, "")
                 or _parse_decimal(payload.get("amount")) == _parse_decimal(row.get("amount")))
            and (payload.get("currency") in (None, "")
                 or str(payload.get("currency")).upper() == str(row.get("currency")).upper())
            and (payload.get("fee_category") in (None, "")
                 or payload.get("fee_category") == row.get("fee_category"))
        ):
            payload["confidence"] = legacy_confidence
            for key in ("amount", "currency", "fee_category"):
                if payload.get(key) in (None, ""):
                    payload[key] = row.get(key)
        if anchor_id:
            assignments_by_anchor[anchor_id].append(payload)
            explicitly_assigned_financial_ids.add(
                str(assignment.get("financial_document_id") or "")
            )
        else:
            unanchored_assignments.append(payload)

    legacy_documents = [
        document
        for document in active_financial_documents.values()
        if str(document.get("document_type") or "") == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
        and str(document.get("document_id") or "") not in explicitly_assigned_financial_ids
        and str(document.get("parse_status") or "")
        in {FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED, FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED}
    ]
    legacy_document: dict[str, Any] | None = None
    legacy_lines: list[dict[str, Any]] = []
    if len(actual_payments) == 1 and len(legacy_documents) == 1:
        candidate = legacy_documents[0]
        normalized = _mapping_or_json(
            candidate.get("normalized_parse") or candidate.get("normalized_parse_json")
        )
        candidate_warnings = _string_list(candidate.get("warnings")) or _list_or_json(
            candidate.get("warnings_json")
        )
        candidate_errors = _string_list(candidate.get("errors")) or _list_or_json(
            candidate.get("errors_json")
        )
        match_status = str(
            candidate.get("order_match_status")
            or normalized.get("order_match_status")
            or ""
        )
        eligible_lines = [
            line
            for line in lines_by_document.get(str(candidate.get("document_id") or ""), [])
            if str(line.get("category") or "") in BANK_FEE_CATEGORIES
            and str(line.get("status") or "") not in {"excluded", "needs_review"}
        ]
        if (
            eligible_lines
            and not candidate_warnings
            and not candidate_errors
            and match_status not in {"ambiguous", "mismatch", "needs_review", "unmatched"}
        ):
            legacy_document = candidate
            legacy_lines = eligible_lines

    blocks: list[dict[str, Any]] = []
    for index, payment in enumerate(actual_payments, start=1):
        payment_id = str(payment.get("document_id") or "")
        linked_financial_id = str(payment.get("linked_financial_document_id") or "")
        aliases = {payment_id, linked_financial_id} - {""}
        assignments = [
            item
            for alias in aliases
            for item in assignments_by_anchor.get(alias, [])
        ]
        assignments = list(
            {
                str(item.get("semantic_operation_id") or json.dumps(item, sort_keys=True, default=str)): item
                for item in assignments
            }.values()
        )
        explicit_confirmed = [
            item
            for item in assignments
            if str(item.get("financial_document_id") or "") in confirmed_financial_ids
            and str(item.get("confidence") or "")
            in {BANK_FEE_CONFIDENCE_STRONG, BANK_FEE_CONFIDENCE_PROBABLE}
        ]
        explicit_review = [item for item in assignments if item not in explicit_confirmed]
        confirmation = confirmation_by_payment.get(payment_id)
        payment_fingerprint = supplier_payment_fee_fingerprint(payment)
        confirmation_is_current = bool(
            confirmation
            and str(confirmation.get("payment_fingerprint") or "") == payment_fingerprint
        )
        evidence_source = ""
        fee_rows: list[dict[str, Any]] = []
        if explicit_confirmed and not explicit_review:
            status = "complete"
            evidence_source = "explicit_assignment"
            fee_rows = explicit_confirmed
        elif explicit_review:
            status = "needs_review"
            evidence_source = "ambiguous_assignment"
            fee_rows = assignments
        elif confirmation_is_current:
            status = "complete"
            evidence_source = "audited_zero_fee"
        elif legacy_document is not None:
            status = "complete"
            evidence_source = "legacy_deterministic_single_payment"
            fee_rows = legacy_lines
        elif legacy_documents or unanchored_assignments:
            status = "needs_review"
            evidence_source = "legacy_ambiguous"
        else:
            status = "missing"
            evidence_source = "missing"
        fee_totals_decimal: dict[str, Decimal] = {}
        for item in fee_rows:
            currency = str(item.get("currency") or "").upper()
            amount_value = _parse_decimal(item.get("amount"))
            if amount_value is None and item.get("debit_cny") not in (None, ""):
                amount_value = _parse_decimal(item.get("debit_cny"))
                currency = "CNY"
            if amount_value is None and item.get("debit_rub") not in (None, ""):
                amount_value = _parse_decimal(item.get("debit_rub"))
                currency = "RUB"
            if amount_value is None and item.get("amount_rub") not in (None, ""):
                amount_value = _parse_decimal(item.get("amount_rub"))
                currency = "RUB"
            if amount_value is None or not currency:
                continue
            fee_totals_decimal[currency] = fee_totals_decimal.get(
                currency, Decimal("0")
            ) + abs(amount_value)
        fee_totals = {
            currency: _decimal_to_float(value)
            for currency, value in sorted(fee_totals_decimal.items())
        }
        currencies = sorted(fee_totals)
        categories = sorted(
            {
                str(item.get("fee_category") or item.get("category") or "")
                for item in fee_rows
                if str(item.get("fee_category") or item.get("category") or "")
            }
        )
        payment_number = str(
            payment.get("document_number")
            or _mapping_or_json(payment.get("parsed_payload")).get("document_number")
            or index
        )
        payment_date = str(payment.get("operation_date") or payment.get("document_date") or "")[:10]
        blocks.append(
            {
                "payment_document_id": payment_id,
                "payment_linked_financial_document_id": linked_financial_id,
                "payment_fingerprint": payment_fingerprint,
                "payment_number": payment_number,
                "payment_date": payment_date,
                "payment_amount": _decimal_to_float(
                    _parse_decimal(payment.get("cny_amount") or payment.get("amount"))
                ),
                "payment_currency": str(payment.get("currency") or "CNY").upper(),
                "future": False,
                "status": status,
                "complete": status == "complete",
                "status_label_ru": {
                    "complete": "Комиссии подтверждены",
                    "missing": "Комиссии не загружены",
                    "needs_review": "Требует привязки/проверки",
                }[status],
                "evidence_source": evidence_source,
                "fee_line_count": len(fee_rows),
                **({"allocation_comment": " ".join(
                    f"По выписке {item['bank_amount']} {item['currency']}, на этот инвойс отнесено {item['amount']} {item['currency']} пропорционально оплате по ПП № {payment_number}."
                    for item in fee_rows if item.get("payment_line_id") and item.get("bank_amount") is not None
                )} if payment.get("invoice_payment_line") else {}),
                "fee_total": fee_totals.get(currencies[0]) if len(currencies) == 1 else None,
                "fee_currency": currencies[0] if len(currencies) == 1 else "",
                "fee_totals": fee_totals,
                "fee_categories": categories,
                "zero_fee_confirmation": dict(confirmation or {}) if confirmation_is_current else {},
                # Zero-fee is affirmative evidence that no charge exists.  It
                # must not be offered as a shortcut around ambiguous imported
                # fee evidence, which still needs an operator linkage decision.
                "can_confirm_zero_fee": status == "missing",
                "blocker": (
                    "Для этого платежа не загружены банковские комиссии и не подтверждено их отсутствие."
                    if status == "missing"
                    else "Комиссии требуют однозначной привязки к этому платежу."
                    if status == "needs_review"
                    else ""
                ),
            }
        )
    if not bool(payment_readiness.get("complete")):
        blocks.append(
            {
                "payment_document_id": "",
                "payment_fingerprint": "",
                "payment_number": "",
                "payment_date": "",
                "future": True,
                "status": "missing",
                "complete": False,
                "status_label_ru": "Комиссии к следующей оплате не загружены",
                "evidence_source": "future_payment",
                "fee_line_count": 0,
                "fee_total": None,
                "fee_currency": "",
                "fee_totals": {},
                "fee_categories": [],
                "zero_fee_confirmation": {},
                "can_confirm_zero_fee": False,
                "blocker": "Следующий платёж ещё не существует.",
            }
        )
    return {
        "status": (
            "complete"
            if actual_payments
            and all(item.get("complete") for item in blocks if not item.get("future"))
            else "pending"
        ),
        "actual_payment_count": len(actual_payments),
        "future_placeholder_count": sum(1 for item in blocks if item.get("future")),
        "blocks": blocks,
    }


def supplier_payment_fee_fingerprint(payment: Mapping[str, Any]) -> str:
    from packages.application import supplier_payment_parts as invoice_parts
    payload = {
        "document_id": str(payment.get("document_id") or ""),
        "linked_financial_document_id": str(payment.get("linked_financial_document_id") or ""),
        "operation_date": str(payment.get("operation_date") or payment.get("document_date") or "")[:10],
        "amount": str(payment.get("bank_amount_cny") or payment.get("cny_amount") or payment.get("amount") or ""),
        **({"allocation_revision": revision} if (revision := invoice_parts.distribution(payment).get("revision")) else {}),
        "currency": str(payment.get("currency") or "CNY").upper(),
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def build_supplier_financial_readiness(
    *,
    payment_readiness: Mapping[str, Any],
    financial_documents: Iterable[Mapping[str, Any]],
    document_controls: Iterable[Mapping[str, Any]] = (),
    payment_fee_blocks: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Combine payment and only money-affecting evidence into exact-cost readiness."""

    active_by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in financial_documents:
        document = dict(raw)
        if str(document.get("parse_status") or "") == FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED:
            continue
        active_by_type[str(document.get("document_type") or "")].append(document)
    blockers = [dict(item) for item in payment_readiness.get("blockers") or []]
    if not bool(payment_readiness.get("complete")) and not blockers:
        blockers.append(
            {"code": "supplier_payment_incomplete", "reason_ru": "Поставщик оплачен не полностью."}
        )
    for document_type in sorted(FINANCIAL_READINESS_REQUIRED_DOCUMENT_TYPES):
        documents = active_by_type.get(document_type) or []
        if not documents:
            blockers.append(
                {
                    "code": f"financial_document_missing:{document_type}",
                    "reason_ru": "Не загружен финансово влияющий документ.",
                }
            )
            continue
        if not any(
            str(item.get("parse_status") or "")
            in {FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED, FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED}
            for item in documents
        ):
            blockers.append(
                {
                    "code": f"financial_document_unconfirmed:{document_type}",
                    "reason_ru": "Финансово влияющий документ требует проверки.",
                }
            )
    actual_fee_blocks = [
        dict(item)
        for item in (payment_fee_blocks or [])
        if not bool(item.get("future"))
    ]
    if payment_fee_blocks is None:
        legacy_fee_documents = active_by_type.get(FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT) or []
        if legacy_fee_documents:
            actual_fee_blocks = [
                {
                    "status": "complete"
                    if any(
                        str(item.get("parse_status") or "")
                        in {FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED, FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED}
                        for item in legacy_fee_documents
                    )
                    else "needs_review",
                    "future": False,
                }
            ]
    if bool(payment_readiness.get("confirmed_document_count")) and not actual_fee_blocks:
        blockers.append(
            {
                "code": "payment_fee_block_missing",
                "reason_ru": "Для подтверждённого платежа не загружены комиссии и не подтверждено их отсутствие.",
            }
        )
    for block in actual_fee_blocks:
        status = str(block.get("status") or "missing")
        if status == "complete":
            continue
        blockers.append(
            {
                "code": (
                    "payment_fee_block_needs_review"
                    if status == "needs_review"
                    else "payment_fee_block_missing"
                ),
                "reason_ru": str(
                    block.get("blocker")
                    or (
                        "Комиссии требуют однозначной привязки к платежу."
                        if status == "needs_review"
                        else "Для платежа не загружены комиссии и не подтверждено их отсутствие."
                    )
                ),
            }
        )
    for control in document_controls:
        if bool(control.get("cost_affecting")) and not bool(control.get("conserved")):
            blockers.append(
                {
                    "code": "financial_component_incomplete",
                    "reason_ru": "Не все финансовые компоненты подтверждены и распределены.",
                }
            )
            break
    blockers = _dedupe_supplier_readiness_reasons(blockers)
    return {
        "status": "ready" if not blockers else "pending",
        "ready": not blockers,
        "status_label_ru": "Финансовая готовность подтверждена" if not blockers else "Не все финансовые данные подтверждены",
        "payment": dict(payment_readiness),
        "payment_fee_blocks": actual_fee_blocks,
        "blockers": blockers,
        "excluded_informational_types": [
            FINANCIAL_DOCUMENT_TYPE_PACKING_LIST,
            FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT,
        ],
    }


def _mapping_or_json(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _list_or_json(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item or "").strip()]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        if isinstance(parsed, list):
            return [str(item) for item in parsed if str(item or "").strip()]
    return []


def _dedupe_supplier_readiness_reasons(
    values: Iterable[Mapping[str, Any]],
) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for value in values:
        code = str(value.get("code") or "financial_readiness_pending")
        if code in seen:
            continue
        seen.add(code)
        result.append(
            {
                "code": code,
                "reason_ru": str(value.get("reason_ru") or "Финансовые данные требуют проверки."),
            }
        )
    return result


@dataclass(frozen=True)
class UsdRateResult:
    requested_date: str
    effective_date: str
    rate_value: Decimal | None
    source: str
    status: str
    error: str = ""


class CbrUsdRateProvider:
    """Official CBR XML daily-rate provider with previous-effective-date semantics."""

    def __init__(self, *, timeout_seconds: float = 6.0) -> None:
        self.timeout_seconds = timeout_seconds

    def get_usd_rate(self, requested_date: str) -> UsdRateResult:
        normalized = _optional_iso_date(requested_date)
        if not normalized:
            return UsdRateResult(
                requested_date=str(requested_date or ""),
                effective_date="",
                rate_value=None,
                source=FX_RATE_SOURCE_CBR,
                status=FX_RATE_STATUS_MISSING,
                error="requested_date_missing",
            )
        try:
            parsed = date.fromisoformat(normalized)
            query = urllib_parse.urlencode({"date_req": parsed.strftime("%d/%m/%Y")})
            url = f"https://www.cbr.ru/scripts/XML_daily.asp?{query}"
            with urllib_request.urlopen(url, timeout=self.timeout_seconds) as response:
                payload = response.read()
            root = ET.fromstring(payload)
            effective_raw = str(root.attrib.get("Date") or "").strip()
            effective_date = _parse_date(effective_raw) or normalized
            for valute in root.findall("Valute"):
                if (valute.findtext("CharCode") or "").strip().upper() != "USD":
                    continue
                value = _parse_decimal(valute.findtext("Value") or "")
                nominal = _parse_decimal(valute.findtext("Nominal") or "1") or Decimal("1")
                if value is None or nominal == 0:
                    break
                return UsdRateResult(
                    requested_date=normalized,
                    effective_date=effective_date,
                    rate_value=_quantize_rate(value / nominal),
                    source=FX_RATE_SOURCE_CBR,
                    status=FX_RATE_STATUS_OK,
                )
            return UsdRateResult(
                requested_date=normalized,
                effective_date=effective_date,
                rate_value=None,
                source=FX_RATE_SOURCE_CBR,
                status=FX_RATE_STATUS_MISSING,
                error="usd_rate_not_found",
            )
        except Exception as exc:
            return UsdRateResult(
                requested_date=normalized,
                effective_date="",
                rate_value=None,
                source=FX_RATE_SOURCE_CBR,
                status=FX_RATE_STATUS_PENDING,
                error=str(exc),
            )


class StaticUsdRateProvider:
    """Test/development rate provider. No network access."""

    def __init__(self, rates: Mapping[str, Decimal | float | int | str]) -> None:
        self.rates = {str(key): _parse_decimal(value) for key, value in rates.items()}

    def get_usd_rate(self, requested_date: str) -> UsdRateResult:
        normalized = _optional_iso_date(requested_date)
        value = self.rates.get(normalized or "")
        if normalized and value is not None:
            return UsdRateResult(
                requested_date=normalized,
                effective_date=normalized,
                rate_value=_quantize_rate(value),
                source="fixture",
                status=FX_RATE_STATUS_OK,
            )
        return UsdRateResult(
            requested_date=normalized or str(requested_date or ""),
            effective_date="",
            rate_value=None,
            source="fixture",
            status=FX_RATE_STATUS_MISSING,
            error="fixture_rate_missing",
        )


TextExtractor = Callable[[bytes, str], tuple[str, dict[str, Any], list[str]]]


def calculate_factual_supply_expenses_rub(
    documents: list[Mapping[str, Any]],
    expense_lines: list[Mapping[str, Any]],
) -> Decimal:
    active_documents = [
        dict(document)
        for document in documents
        if str(document.get("parse_status") or "") != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
    ]
    active_lines = [
        dict(line)
        for line in expense_lines
        if any(str(document.get("document_id") or "") == str(line.get("financial_document_id") or "") for document in active_documents)
    ]
    return _factual_supply_expenses_rub(active_documents, active_lines) or Decimal("0")


class SupplierFinancialDocumentsBlock:
    def __init__(
        self,
        *,
        runtime: RegistryUploadDbBackedRuntime,
        timestamp_factory: Callable[[], str] | None = None,
        usd_rate_provider: Any | None = None,
        pdf_text_extractor: TextExtractor | None = None,
    ) -> None:
        self.runtime = runtime
        self.timestamp_factory = timestamp_factory or _default_timestamp_factory
        self.usd_rate_provider = usd_rate_provider or CbrUsdRateProvider()
        self.pdf_text_extractor = pdf_text_extractor or extract_pdf_text_layer
        self.runtime.cleanup_expired_supplier_confirmation_previews(
            now=self.timestamp_factory()
        )
        self._cleanup_expired_bank_fee_previews()

    def list_documents(
        self,
        supplier_order_id: str,
        *,
        refresh_saved_parses: bool = True,
    ) -> dict[str, Any]:
        self._ensure_supplier_order(supplier_order_id)
        shipment = _supplier_order_shipment_with_linked_contract(self.runtime, self.runtime.load_supplier_shipment(supplier_order_id) or {})
        from packages.application import supplier_payment_parts as invoice_parts
        facts = invoice_parts.runtime_sources(self.runtime, supplier_order_id)
        facts = invoice_parts.dto_sources(facts) if facts is not None else None
        stored_documents = facts["financial_documents"] if facts is not None else self.runtime.list_supplier_financial_documents(supplier_order_id)
        all_documents = [
            apply_supplier_order_document_match(self._with_download_path(item), shipment)
            for item in (
                self._refresh_saved_document_parses(stored_documents)
                if refresh_saved_parses and facts is None
                else stored_documents
            )
        ]
        documents = [
            item
            for item in all_documents
            if str(item.get("parse_status") or "")
            != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
        ]
        archived_documents = [
            item
            for item in all_documents
            if str(item.get("parse_status") or "")
            == FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
        ]
        active_document_ids = {
            str(item.get("document_id") or "") for item in documents
        }
        lines = self._with_cny_fee_equivalents(
            [
                item
                for item in (facts["financial_expense_lines"] if facts is not None else self.runtime.list_supplier_financial_expense_lines(supplier_order_id))
                if str(item.get("financial_document_id") or "") in active_document_ids
            ], facts=facts
        )
        return {
            "contract_name": "sheet_vitrina_v1_supplier_financial_documents",
            "status": "ok",
            "supplier_order_id": supplier_order_id,
            "documents": documents,
            "archived_documents": archived_documents,
            "expense_lines": lines,
            "summary": self._with_canonical_exact_cost(
                supplier_order_id,
                build_financial_summary(documents, lines, shipment=shipment),
            ),
        }

    def list_shipment_registry(self) -> dict[str, Any]:
        rows = self.runtime.list_supplier_shipments()
        contexts: list[dict[str, Any]] = []
        for row in rows:
            shipment_id = str(row.get("shipment_id") or "").strip()
            if not shipment_id:
                continue
            contexts.append(self._shipment_registry_context(shipment_id, fallback_header=row))
        return build_supplier_shipment_registry(contexts)

    def compare_registry_quote(
        self,
        shipment_id: str,
        *,
        file_bytes: bytes,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_supplier_order(shipment_id)
        if not file_bytes:
            raise ValueError("quote comparison upload file is empty")
        filename = _safe_filename(uploaded_filename or "logistics-quote.pdf")
        if Path(filename).suffix.lower() != ".pdf":
            raise ValueError("quote comparison upload must be a PDF file")
        content_type = str(uploaded_content_type or "").split(";", 1)[0].strip().lower() or FINANCIAL_DOCUMENT_CONTENT_TYPE
        parsed = parse_financial_document_pdf(
            file_bytes,
            filename=filename,
            text_extractor=self.pdf_text_extractor,
        )
        normalized = dict(parsed.get("normalized_parse") or {})
        warnings = _string_list(parsed.get("warnings"))
        errors = _string_list(parsed.get("errors"))
        if str(normalized.get("document_type") or "") != FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE:
            if not errors:
                errors.append("uploaded file was not recognized as a logistics quote")
            raise ValueError("comparison PDF must be a logistics quote")
        expense_lines = [dict(item) for item in parsed.get("expense_lines") or []]
        rate_result = self._rate_for_document(normalized)
        if rate_result is not None:
            normalized["cbr_usd_rate"] = _rate_result_to_dict(rate_result)
            if rate_result.status != FX_RATE_STATUS_OK:
                warnings.append(f"CBR USD rate is pending or missing for {rate_result.requested_date}")
            else:
                _apply_usd_rate_to_parse(normalized, expense_lines, rate_result.rate_value)
        parse_status = _parse_status_for_payload(parsed, warnings, errors, rate_result)
        if parse_status == FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR:
            raise ValueError("; ".join(errors) or "comparison PDF parser returned parse_error")
        now = self.timestamp_factory()
        document_id = "temp_quote_comparison"
        document = {
            "document_id": document_id,
            "supplier_order_id": str(shipment_id or "").strip(),
            "document_type": normalized.get("document_type") or "",
            "original_filename": filename,
            "stored_file_path": "",
            "file_content_type": content_type,
            "file_sha256": hashlib.sha256(file_bytes).hexdigest(),
            "uploaded_at": now,
            "updated_at": now,
            "parse_status": parse_status,
            "vendor": normalized.get("vendor") or "",
            "document_number": normalized.get("document_number") or "",
            "document_date": normalized.get("document_date") or normalized.get("quote_date") or "",
            "currency": normalized.get("currency") or "",
            "total_amount": _decimal_to_float(_parse_decimal(normalized.get("total_amount"))),
            "total_amount_rub": _decimal_to_float(_parse_decimal(normalized.get("total_amount_rub"))),
            "vat_rate": _decimal_to_float(_parse_decimal(normalized.get("vat_rate"))),
            "vat_amount_rub": _decimal_to_float(_parse_decimal(normalized.get("vat_amount_rub"))),
            "due_date": normalized.get("due_date") or "",
            "route": normalized.get("route") or "",
            "contract_ref": normalized.get("contract_ref") or normalized.get("contract") or "",
            "cbr_usd_rate_requested_date": rate_result.requested_date if rate_result else "",
            "cbr_usd_rate_effective_date": rate_result.effective_date if rate_result else "",
            "cbr_usd_rate_value": _decimal_to_float(rate_result.rate_value if rate_result else None),
            "rate_source": rate_result.source if rate_result else "",
            "rate_source_status": rate_result.status if rate_result else "",
            "raw_parse": dict(parsed.get("raw_parse") or {}),
            "normalized_parse": normalized,
            "parser_version": parsed.get("parser_version") or FINANCIAL_DOCUMENT_PARSER_VERSION,
            "warnings": _dedupe_strings(warnings),
            "errors": _dedupe_strings(errors),
        }
        stored_lines = [
            _expense_line_for_storage(
                line,
                supplier_order_id=str(shipment_id or "").strip(),
                document_id=document_id,
                sort_order=index,
            )
            for index, line in enumerate(expense_lines, start=1)
        ]
        shipment_context = self._shipment_registry_context(shipment_id)
        quote_context = {
            "shipment_id": "temporary_quote",
            "header": {},
            "lines": [],
            "documents": [document],
            "expense_lines": stored_lines,
            "summary": build_financial_summary([document], stored_lines),
        }
        return build_supplier_shipment_registry_quote_comparison(
            quote_context=quote_context,
            shipment_context=shipment_context,
            uploaded_filename=filename,
        )

    def parse_document_preview(
        self,
        file_bytes: bytes,
        *,
        uploaded_filename: str | None = None,
    ) -> dict[str, Any]:
        filename = _safe_filename(uploaded_filename or "financial-document.pdf")
        return parse_financial_document_upload(
            file_bytes,
            filename=filename,
            text_extractor=self.pdf_text_extractor,
        )

    def preview_document_upload(
        self,
        supplier_order_id: str,
        *,
        file_bytes: bytes,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        manual_payment_date: str | None = None,
        actor: str = "",
        ttl_seconds: int = 900,
    ) -> dict[str, Any]:
        """Parse and stage a file without creating active accounting evidence."""

        self._ensure_supplier_order(supplier_order_id)
        if not file_bytes:
            raise ValueError("financial document upload file is empty")
        filename = _safe_filename(uploaded_filename or "financial-document.pdf")
        if Path(filename).suffix.lower() not in FINANCIAL_DOCUMENT_ALLOWED_EXTENSIONS:
            raise ValueError("financial document upload must be a PDF, XLS or XLSX file")
        file_sha256 = hashlib.sha256(file_bytes).hexdigest()
        parsed = (
            self._cached_bank_fee_source_parse(file_sha256)
            if Path(filename).suffix.lower() == ".pdf"
            else None
        ) or self.parse_document_preview(file_bytes, uploaded_filename=filename)
        normalized = dict(parsed.get("normalized_parse") or {})
        warnings = _string_list(parsed.get("warnings"))
        errors = _string_list(parsed.get("errors"))
        if (
            str(normalized.get("document_type") or "")
            == FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION
            and not str(normalized.get("document_date") or "").strip()
        ):
            normalized_date = _optional_iso_date(manual_payment_date)
            if not normalized_date:
                return {
                    "contract_name": "sheet_vitrina_v1_supplier_financial_document_preview",
                    "status": "payment_date_required",
                    "preview_required": True,
                    "durable_saved": False,
                    "active_saved": False,
                    "manual_field": "payment_date",
                    "message": "Дата платежа не распознана. Укажите и подтвердите дату платежа.",
                    "normalized_parse": normalized,
                    "warnings": warnings,
                }
            normalized["document_date"] = normalized_date
        all_documents = self.runtime.list_supplier_financial_documents(
            supplier_order_id
        )
        exact_duplicates = [
            item
            for item in all_documents
            if str(item.get("file_sha256") or "") == file_sha256
        ]
        parsed_document_type = str(normalized.get("document_type") or "")
        classification_mismatches = [
            item
            for item in exact_duplicates
            if str(item.get("document_type") or "") != parsed_document_type
        ]
        matching_exact_duplicates = [
            item
            for item in exact_duplicates
            if str(item.get("document_type") or "") == parsed_document_type
        ]
        semantic_key = _financial_document_semantic_key_from_parse(normalized)
        semantic_duplicates = [
            item
            for item in all_documents
            if str(item.get("file_sha256") or "") != file_sha256
            and _financial_document_semantic_key(item) == semantic_key
            and any(semantic_key)
        ]
        active_exact = next(
            (
                item
                for item in matching_exact_duplicates
                if str(item.get("parse_status") or "")
                != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
            ),
            None,
        )
        excluded_exact = next(
            (
                item
                for item in matching_exact_duplicates
                if str(item.get("parse_status") or "")
                == FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
            ),
            None,
        )
        durable_bank_exact = (
            self._find_bank_fee_preview(
                supplier_order_id=supplier_order_id,
                source_sha256=file_sha256,
            )
            if parsed_document_type
            == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
            else None
        )
        token = "sfc_" + uuid4().hex
        created_at = self.timestamp_factory()
        expires_at = _confirmation_expiry(created_at, ttl_seconds)
        staging_dir = (
            self.runtime.runtime_dir
            / "supplier_financial_staging"
            / token
        )
        staging_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
        os.chmod(staging_dir, 0o700)
        self._fsync_directory_lineage(
            staging_dir,
            stop=self.runtime.runtime_dir,
        )
        staging_path = staging_dir / filename
        self._write_private_bytes(staging_path, file_bytes)
        target_revision = self._financial_target_revision(supplier_order_id)
        preview_payload = {
            "filename": filename,
            "content_type": _financial_document_content_type(
                filename, uploaded_content_type
            ),
            "staging_path": str(staging_path.relative_to(self.runtime.runtime_dir)),
            "file_sha256": file_sha256,
            "manual_payment_date": str(manual_payment_date or ""),
            "actor": str(actor or ""),
            "normalized_parse": normalized,
            "warnings": warnings,
            "errors": errors,
            "preview_results": _financial_document_preview_results(
                {**dict(parsed), "normalized_parse": normalized}
            ),
            "active_exact_document_id": str(
                (active_exact or {}).get("document_id") or ""
            ),
            "excluded_exact_document_id": str(
                (excluded_exact or {}).get("document_id") or ""
            ),
            "semantic_duplicate_ids": [
                str(item.get("document_id") or "") for item in semantic_duplicates
            ],
            "classification_mismatch_ids": [
                str(item.get("document_id") or "")
                for item in classification_mismatches
            ],
        }
        try:
            self.runtime.save_supplier_confirmation_preview(
                token=token,
                confirmation_type="financial_document_upload",
                supplier_order_id=supplier_order_id,
                subject_id="",
                target_revision=target_revision,
                source_sha256=file_sha256,
                payload=preview_payload,
                created_at=created_at,
                expires_at=expires_at,
            )
        except Exception:
            staging_path.unlink(missing_ok=True)
            try:
                staging_dir.rmdir()
            except OSError:
                pass
            raise
        duplicate_action = (
            "idempotent_active"
            if active_exact
            else "restore_excluded"
            if excluded_exact
            else "parser_reclassification"
            if classification_mismatches
            else "idempotent_active"
            if durable_bank_exact
            else "semantic_warning"
            if semantic_duplicates
            else "create"
        )
        duplicate_warnings = []
        if active_exact or durable_bank_exact:
            duplicate_warnings.append(
                "Файл с тем же SHA уже загружен; повторное хранение и разбор не выполняются."
            )
        if excluded_exact:
            duplicate_warnings.append(
                "Файл с тем же SHA находится в архиве; будет предложено восстановление."
            )
        if classification_mismatches:
            duplicate_warnings.append(
                "Файл с тем же SHA сохранён под другим типом документа. "
                "Архивная запись останется в audit, а новый parser result будет staged отдельно."
            )
        if semantic_duplicates:
            duplicate_warnings.append(
                "Найден вероятный дубликат с теми же типом, номером, датой, суммой и валютой."
            )
        return {
            "contract_name": "sheet_vitrina_v1_supplier_financial_document_preview",
            "status": "preview",
            "preview_required": True,
            "active_saved": False,
            "expense_lines_created": 0,
            "confirmation_token": token,
            "expires_at": expires_at,
            "supplier_order_id": supplier_order_id,
            "shipment": self._shipment_identity(supplier_order_id),
            "document": _financial_document_preview_projection(
                normalized,
                filename=filename,
                file_sha256=file_sha256,
            ),
            "detected_results": _financial_document_preview_results(
                {**dict(parsed), "normalized_parse": normalized}
            ),
            "warnings": _dedupe_strings([*warnings, *duplicate_warnings]),
            "errors": errors,
            "duplicate_action": duplicate_action,
            "duplicates": [
                _financial_document_duplicate_projection(item)
                for item in [*exact_duplicates, *semantic_duplicates]
            ],
        }

    def confirm_document_upload(
        self,
        supplier_order_id: str,
        *,
        confirmation_token: str,
        allow_semantic_duplicate: bool = False,
        duplicate_reason: str = "",
        selected_result_ids: Iterable[str] | None = None,
        skip_target_revision_check: bool = False,
    ) -> dict[str, Any]:
        preview = self._validated_confirmation(
            confirmation_token,
            confirmation_type="financial_document_upload",
            supplier_order_id=supplier_order_id,
        )
        if preview.get("consumed_at"):
            return {**dict(preview.get("result") or {}), "idempotent": True}
        data = dict(preview.get("payload") or {})
        preview_results = [dict(item) for item in data.get("preview_results") or []]
        known_result_ids = {
            str(item.get("result_id") or "") for item in preview_results
        } - {""}
        selected_ids = (
            {
                str(item or "").strip()
                for item in selected_result_ids
                if str(item or "").strip()
            }
            if selected_result_ids is not None
            else {
                str(item.get("result_id") or "")
                for item in preview_results
                if bool(item.get("default_selected"))
            }
        )
        if selected_ids - known_result_ids:
            raise ValueError("selected preview result does not belong to this confirmation token")
        if (
            preview_results
            and not selected_ids
            and not str(data.get("active_exact_document_id") or "")
            and not str(data.get("excluded_exact_document_id") or "")
            and str(dict(data.get("normalized_parse") or {}).get("document_type") or "")
            != FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
        ):
            raise ValueError("select at least one detected result before confirmation")
        if (
            not skip_target_revision_check
            and preview.get("target_revision")
            != self._financial_target_revision(supplier_order_id)
        ):
            raise ValueError(
                "confirmation token is stale; shipment or document dependencies changed"
            )
        staging_path = self._resolve_runtime_file(str(data.get("staging_path") or ""))
        file_bytes = staging_path.read_bytes()
        if hashlib.sha256(file_bytes).hexdigest() != str(
            preview.get("source_sha256") or ""
        ):
            raise ValueError("staged source SHA changed; request a new preview")
        current_documents = self.runtime.list_supplier_financial_documents(
            supplier_order_id
        )
        current_exact = [
            item
            for item in current_documents
            if str(item.get("file_sha256") or "")
            == str(preview.get("source_sha256") or "")
        ]
        parsed_document_type = str(
            dict(data.get("normalized_parse") or {}).get("document_type") or ""
        )
        matching_current_exact = [
            item
            for item in current_exact
            if str(item.get("document_type") or "") == parsed_document_type
        ]
        classification_mismatches = [
            item
            for item in current_exact
            if str(item.get("document_type") or "") != parsed_document_type
        ]
        active_classification_mismatches = [
            item
            for item in classification_mismatches
            if str(item.get("parse_status") or "")
            != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
        ]
        if active_classification_mismatches:
            raise ValueError(
                "the same file is active under another document type; "
                "archive that conflicting classification before confirmation"
            )
        active_exact_id = str(
            next(
                (
                    item.get("document_id")
                    for item in matching_current_exact
                    if str(item.get("parse_status") or "")
                    != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
                ),
                data.get("active_exact_document_id") or "",
            )
        )
        excluded_exact_id = str(
            next(
                (
                    item.get("document_id")
                    for item in matching_current_exact
                    if str(item.get("parse_status") or "")
                    == FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
                ),
                data.get("excluded_exact_document_id") or "",
            )
        )
        semantic_key = _financial_document_semantic_key_from_parse(
            dict(data.get("normalized_parse") or {})
        )
        semantic_ids = sorted(
            {
                *(
                    str(item)
                    for item in data.get("semantic_duplicate_ids") or []
                ),
                *(
                    str(item.get("document_id") or "")
                    for item in current_documents
                    if str(item.get("file_sha256") or "")
                    != str(preview.get("source_sha256") or "")
                    and _financial_document_semantic_key(item) == semantic_key
                    and any(semantic_key)
                ),
            }
            - {""}
        )
        if semantic_ids and not active_exact_id and not excluded_exact_id:
            if not allow_semantic_duplicate or not str(duplicate_reason or "").strip():
                raise ValueError(
                    "semantic duplicate requires explicit confirmation and a reason"
                )
        if active_exact_id:
            active_exact_document = self.runtime.load_supplier_financial_document(
                supplier_order_id=supplier_order_id,
                document_id=active_exact_id,
            )
            if (
                active_exact_document is not None
                and str(active_exact_document.get("document_type") or "")
                == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
            ):
                result = self._bank_fee_statement_preview_response(
                    active_exact_document,
                    idempotent=True,
                )
            else:
                result = self.get_document(supplier_order_id, active_exact_id)
            result.update(
                {
                    "idempotent": True,
                    "duplicate_action": "existing_active",
                    "outcome": "already_present",
                    "active_saved": False,
                }
            )
        elif excluded_exact_id:
            stored = self.runtime.load_supplier_financial_document(
                supplier_order_id=supplier_order_id,
                document_id=excluded_exact_id,
            )
            if stored is None:
                raise ValueError("archived duplicate changed; request a new preview")
            restored_status = _restored_parse_status(stored)
            result = self.update_document_status(
                supplier_order_id,
                excluded_exact_id,
                restored_status,
            )
            if (
                str(stored.get("document_type") or "")
                == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
            ):
                restored = self.runtime.load_supplier_financial_document(
                    supplier_order_id=supplier_order_id,
                    document_id=excluded_exact_id,
                )
                if restored is not None:
                    result = self._bank_fee_statement_preview_response(
                        restored,
                        idempotent=False,
                    )
            result.update(
                {
                    "idempotent": False,
                    "duplicate_action": "restored_excluded",
                    "outcome": "restored",
                    "restored": True,
                }
            )
        else:
            if (
                str((data.get("normalized_parse") or {}).get("document_type") or "")
                == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
            ):
                result = self.upload_bank_fee_statement_preview(
                    supplier_order_id,
                    file_bytes=file_bytes,
                    uploaded_filename=str(data.get("filename") or ""),
                    uploaded_content_type=str(data.get("content_type") or ""),
                )
            else:
                result = self.upload_document(
                    supplier_order_id,
                    file_bytes=file_bytes,
                    uploaded_filename=str(data.get("filename") or ""),
                    uploaded_content_type=str(data.get("content_type") or ""),
                    manual_payment_date=str(data.get("manual_payment_date") or "") or None,
                    manual_payment_date_actor=str(data.get("actor") or ""),
                    selected_result_ids=selected_ids,
                    expected_result_ids=known_result_ids,
                )
            result["duplicate_action"] = (
                "parser_reclassification"
                if classification_mismatches
                else "explicit_semantic_duplicate"
                if semantic_ids
                else "created"
            )
            result["outcome"] = "created"
            if classification_mismatches:
                result["superseded_archived_document_ids"] = [
                    str(item.get("document_id") or "")
                    for item in classification_mismatches
                ]
            if semantic_ids:
                result["duplicate_reason"] = str(duplicate_reason or "").strip()
        result_document_id = str(result.get("document_id") or "")
        if bool(result.get("durable_preview")) and not bool(
            result.get("active_saved")
        ):
            completed = self.runtime.complete_supplier_confirmation_preview(
                token=confirmation_token,
                consumed_at=self.timestamp_factory(),
                result=result,
            )
            return dict(completed.get("result") or result)
        readback = self.runtime.load_supplier_financial_document(
            supplier_order_id=supplier_order_id,
            document_id=result_document_id,
        )
        if (
            readback is None
            or str(readback.get("supplier_order_id") or "") != supplier_order_id
            or str(readback.get("parse_status") or "")
            == FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
        ):
            raise ValueError(
                "financial document commit readback did not confirm the target shipment"
            )
        result.update(
            {
                "document_id": result_document_id,
                "supplier_order_id": supplier_order_id,
                "readback_confirmed": True,
            }
        )
        completed = self.runtime.complete_supplier_confirmation_preview(
            token=confirmation_token,
            consumed_at=self.timestamp_factory(),
            result=result,
        )
        return dict(completed.get("result") or result)

    def preview_document_delete(
        self,
        supplier_order_id: str,
        document_id: str,
        *,
        ttl_seconds: int = 900,
    ) -> dict[str, Any]:
        self._ensure_supplier_order(supplier_order_id)
        document = self.runtime.load_supplier_financial_document(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
        )
        if document is None:
            raise ValueError(f"financial document not found: {document_id}")
        if (
            str(document.get("parse_status") or "")
            == FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
        ):
            raise ValueError("financial document is already archived")
        token = "sfc_" + uuid4().hex
        created_at = self.timestamp_factory()
        expires_at = _confirmation_expiry(created_at, ttl_seconds)
        revision = _financial_document_revision(document)
        allocation = _document_allocated_amount(document)
        self.runtime.save_supplier_confirmation_preview(
            token=token,
            confirmation_type="financial_document_delete",
            supplier_order_id=supplier_order_id,
            subject_id=document_id,
            target_revision=revision,
            source_sha256=str(document.get("file_sha256") or ""),
            payload={"document_id": document_id, "allocated_amount_rub": allocation},
            created_at=created_at,
            expires_at=expires_at,
        )
        return {
            "contract_name": "sheet_vitrina_v1_supplier_financial_document_delete_preview",
            "status": "preview",
            "preview_required": True,
            "confirmation_token": token,
            "expires_at": expires_at,
            "supplier_order_id": supplier_order_id,
            "shipment": self._shipment_identity(supplier_order_id),
            "document": _financial_document_duplicate_projection(document),
            "allocated_amount_rub": allocation,
            "warning": (
                "Документ будет исключён из активных расходов; полнота расходов "
                "будет сброшена и поставка поставлена в очередь пересчёта."
            ),
        }

    def confirm_document_delete(
        self,
        supplier_order_id: str,
        document_id: str,
        *,
        confirmation_token: str,
    ) -> dict[str, Any]:
        preview = self._validated_confirmation(
            confirmation_token,
            confirmation_type="financial_document_delete",
            supplier_order_id=supplier_order_id,
            subject_id=document_id,
        )
        if preview.get("consumed_at"):
            return {**dict(preview.get("result") or {}), "idempotent": True}
        document = self.runtime.load_supplier_financial_document(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
        )
        if document is None or _financial_document_revision(document) != str(
            preview.get("target_revision") or ""
        ):
            raise ValueError("confirmation token is stale; document changed")
        result = self.delete_document(supplier_order_id, document_id)
        readback = self.runtime.load_supplier_financial_document(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
        )
        if (
            readback is None
            or str(readback.get("parse_status") or "")
            != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
        ):
            raise ValueError(
                "financial document exclusion readback did not confirm archive status"
            )
        result.update(
            {
                "outcome": "excluded",
                "readback_confirmed": True,
                "supplier_order_id": supplier_order_id,
            }
        )
        completed = self.runtime.complete_supplier_confirmation_preview(
            token=confirmation_token,
            consumed_at=self.timestamp_factory(),
            result=result,
        )
        return dict(completed.get("result") or result)

    def _validated_confirmation(
        self,
        token: str,
        *,
        confirmation_type: str,
        supplier_order_id: str,
        subject_id: str = "",
    ) -> dict[str, Any]:
        preview = self.runtime.load_supplier_confirmation_preview(token)
        if preview is None:
            raise ValueError("confirmation token is invalid")
        if (
            str(preview.get("confirmation_type") or "") != confirmation_type
            or str(preview.get("supplier_order_id") or "") != supplier_order_id
            or (
                subject_id
                and str(preview.get("subject_id") or "") != subject_id
            )
        ):
            raise ValueError("confirmation token does not match the requested mutation")
        if (
            not preview.get("consumed_at")
            and _confirmation_is_expired(
                str(preview.get("expires_at") or ""), self.timestamp_factory()
            )
        ):
            raise ValueError("confirmation token expired; request a new preview")
        return preview

    def _financial_target_revision(self, supplier_order_id: str) -> str:
        shipment = self.runtime.load_supplier_shipment(supplier_order_id) or {}
        documents = self.runtime.list_supplier_financial_documents(supplier_order_id)
        material = {
            "shipment_updated_at": str(
                (shipment.get("header") or {}).get("updated_at") or ""
            ),
            "documents": [
                {
                    "document_id": str(item.get("document_id") or ""),
                    "updated_at": str(item.get("updated_at") or ""),
                    "parse_status": str(item.get("parse_status") or ""),
                    "file_sha256": str(item.get("file_sha256") or ""),
                }
                for item in documents
            ],
        }
        return "sha256:" + hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def _shipment_identity(self, supplier_order_id: str) -> dict[str, Any]:
        shipment = self.runtime.load_supplier_shipment(supplier_order_id) or {}
        header = dict(shipment.get("header") or {})
        return {
            "shipment_id": supplier_order_id,
            "invoice_no": str(header.get("invoice_no") or ""),
            "revision": str(header.get("updated_at") or ""),
        }

    def upload_bank_fee_statement_preview(
        self,
        supplier_order_id: str,
        *,
        file_bytes: bytes,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        anchor_choices: Mapping[str, Any] | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        self._ensure_supplier_order(supplier_order_id)
        if not file_bytes:
            raise ValueError("bank statement upload file is empty")
        filename = _safe_filename(uploaded_filename or "bank-fee-statement.pdf")
        if Path(filename).suffix.lower() != ".pdf":
            raise ValueError("bank statement upload must be a PDF file")
        content_type = str(uploaded_content_type or "").split(";", 1)[0].strip().lower() or FINANCIAL_DOCUMENT_CONTENT_TYPE
        file_sha256 = hashlib.sha256(file_bytes).hexdigest()
        existing = self._find_existing_bank_fee_statement(supplier_order_id, file_sha256)
        if existing is not None and not refresh and not anchor_choices:
            return self._bank_fee_statement_preview_response(existing, idempotent=True)

        existing_preview = self._find_bank_fee_preview(
            supplier_order_id=supplier_order_id,
            source_sha256=file_sha256,
        )
        if existing_preview is not None and not refresh and not anchor_choices:
            return self._bank_fee_statement_preview_response(
                existing_preview,
                idempotent=True,
            )

        source_path, parse_path = self._bank_fee_source_paths(file_sha256)
        source_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._fsync_directory_lineage(
            source_path.parent,
            stop=self.runtime.runtime_dir,
        )
        if source_path.is_file():
            if hashlib.sha256(source_path.read_bytes()).hexdigest() != file_sha256:
                raise ValueError("content-addressed bank statement source hash mismatch")
        else:
            self._write_private_bytes(source_path, file_bytes)
        parsed: dict[str, Any]
        if parse_path.is_file():
            cached = json.loads(parse_path.read_text(encoding="utf-8"))
            if (
                str(cached.get("source_sha256") or "") != file_sha256
                or not isinstance(cached.get("parsed"), Mapping)
            ):
                raise ValueError("content-addressed bank statement parse cache mismatch")
            parsed = dict(cached["parsed"])
        else:
            parsed = self._cached_bank_fee_source_parse(file_sha256) or (
                parse_financial_document_pdf(
                    file_bytes,
                    filename=filename,
                    text_extractor=self.pdf_text_extractor,
                )
            )
            self._write_private_json(
                parse_path,
                {
                    "contract_name": "supplier_financial_source_parse_v1",
                    "source_sha256": file_sha256,
                    "parser_version": str(
                        parsed.get("parser_version")
                        or BANK_FEE_STATEMENT_PARSER_VERSION
                    ),
                    "parsed": parsed,
                },
            )
        normalized = dict(parsed.get("normalized_parse") or {})
        if str(normalized.get("document_type") or "") != FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT:
            raise ValueError("uploaded PDF was not recognized as a VTB bank statement for fees")
        raw_parse = dict(parsed.get("raw_parse") or {})
        warnings = _string_list(parsed.get("warnings"))
        errors = _string_list(parsed.get("errors"))
        shipment = _supplier_order_shipment_with_linked_contract(
            self.runtime,
            self.runtime.load_supplier_shipment(supplier_order_id) or {},
        )
        assignments = self.runtime.list_supplier_bank_operation_assignments()
        existing_anchors = {item["semantic_operation_id"]: (item.get("raw") or {}).get("matched_anchor_document_id")
                            for item in assignments}
        preview = build_bank_fee_statement_import_preview(
            normalized,
            shipment=shipment,
            payment_documents=self._supplier_order_payment_documents(supplier_order_id, all_orders=True),
            target_shipment_id=supplier_order_id, anchor_choices=anchor_choices, existing_anchors=existing_anchors,
            existing_operation_ids=self._existing_bank_fee_operation_ids(
                supplier_order_id
            ),
            existing_operation_index=self._existing_bank_fee_operation_index(
                supplier_order_id
            ),
        )
        now = self.timestamp_factory()
        document_id = "fdoc_" + uuid4().hex
        preview["target_revision"] = self._bank_fee_preview_revision(
            supplier_order_id,
            statement_file_sha256=file_sha256,
            exclude_document_id=document_id,
        )
        stored_file_path = _relative_to_runtime(
            self.runtime.runtime_dir,
            source_path,
        )
        parse_status = (
            FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR
            if errors
            else FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
            if preview.get("status") == "needs_review"
            else FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED
        )
        document = {
            "document_id": document_id,
            "supplier_order_id": supplier_order_id,
            "document_type": FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
            "original_filename": filename,
            "stored_file_path": stored_file_path,
            "file_content_type": content_type,
            "file_sha256": file_sha256,
            "uploaded_at": now,
            "updated_at": now,
            "parse_status": parse_status,
            "vendor": normalized.get("bank") or "ВТБ",
            "document_number": normalized.get("statement_number") or normalized.get("document_number") or "",
            "document_date": normalized.get("period_end") or normalized.get("period_start") or "",
            "currency": normalized.get("account_currency") or "",
            "total_amount": None,
            "total_amount_rub": None,
            "vat_rate": None,
            "vat_amount_rub": None,
            "due_date": "",
            "route": "",
            "contract_ref": "",
            "cbr_usd_rate_requested_date": "",
            "cbr_usd_rate_effective_date": "",
            "cbr_usd_rate_value": None,
            "rate_source": "",
            "rate_source_status": "",
            "raw_parse": raw_parse,
            "normalized_parse": {
                **normalized,
                "statement_import": {
                    **preview,
                    "import_status": "preview_pending",
                    "confirmed_at": "",
                },
            },
            "parser_version": parsed.get("parser_version") or BANK_FEE_STATEMENT_PARSER_VERSION,
            "warnings": _dedupe_strings([*warnings, *_string_list(preview.get("warnings"))]),
            "errors": _dedupe_strings(errors),
        }
        expires_at = _confirmation_expiry(now, BANK_FEE_PREVIEW_TTL_SECONDS)
        document["preview_expires_at"] = expires_at
        self._write_private_json(
            self._bank_fee_preview_path(document_id),
            {
                "contract_name": "supplier_bank_fee_durable_preview_v1",
                "source_sha256": file_sha256,
                "target_revision": preview["target_revision"],
                "supplier_order_id": supplier_order_id,
                "document_id": document_id,
                "created_at": now,
                "expires_at": expires_at,
                "document": document,
            },
        )
        durable_readback = self._load_bank_fee_preview(document_id)
        if (
            durable_readback is None
            or str(durable_readback.get("file_sha256") or "") != file_sha256
        ):
            raise ValueError("durable bank statement preview readback failed")
        response = self._bank_fee_statement_preview_response(
            document,
            idempotent=False,
        )
        response.update(
            {
                "durable_preview": True,
                "durable_saved": True,
                "active_saved": False,
                "readback_confirmed": True,
                "source_sha256": file_sha256,
                "target_revision": preview["target_revision"],
                "expires_at": expires_at,
            }
        )
        return response

    def confirm_bank_fee_statement_import(self, supplier_order_id, document_id, **options):
        # Competing previews may name different files, invoices and logical groups
        # of the same statement. Serialize the final read/merge/native transaction.
        import fcntl
        with (self.runtime.runtime_dir / "supplier-bank-statement-confirm.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._confirm_bank_fee_statement_import(supplier_order_id, document_id, **options)

    def _confirm_bank_fee_statement_import(
        self,
        supplier_order_id: str,
        document_id: str,
        *,
        selected_operation_ids: Iterable[str] | None = None,
        expected_source_sha256: str | None = None,
        expected_target_revision: str | None = None,
        defer_downstream: bool = False,
        cny_document_factory: Callable[
            [Mapping[str, Any], Mapping[str, Any]],
            Mapping[str, Any],
        ]
        | None = None,
    ) -> dict[str, Any]:
        self._ensure_supplier_order(supplier_order_id)
        document = self.runtime.load_supplier_financial_document(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
        )
        if document is None:
            document = self._load_bank_fee_preview(document_id)
        if document is None:
            raise ValueError(f"financial document preview not found: {document_id}")
        if str(document.get("document_type") or "") != FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT:
            raise ValueError("financial document is not a bank fee statement")
        normalized = dict(document.get("normalized_parse") or {})
        statement_import = dict(normalized.get("statement_import") or {})
        if (
            str(statement_import.get("logical_grouping_version") or "")
            != BANK_FEE_LOGICAL_GROUPING_VERSION
        ):
            raise ValueError(
                "stale bank fee preview: logical grouping contract changed"
            )
        if document.get("supplier_order_id") != supplier_order_id:
            raise ValueError("Предпросмотр выписки относится к другой поставке.")
        expected_revision = str(statement_import.get("target_revision") or "")
        source_sha256 = str(document.get("file_sha256") or "")
        if (
            not str(expected_source_sha256 or "").strip()
            or str(expected_source_sha256 or "").strip() != source_sha256
        ):
            raise ValueError(
                "exact bank statement source SHA-256 is required for confirm"
            )
        if (
            not str(expected_target_revision or "").strip()
            or str(expected_target_revision or "").strip() != expected_revision
        ):
            raise ValueError(
                "exact bank statement target revision is required for confirm"
            )
        current_revision = self._bank_fee_preview_revision(
            supplier_order_id,
            statement_file_sha256=source_sha256,
            exclude_document_id=document_id,
        )
        confirmed_operation_ids = {
            str(value)
            for value in statement_import.get("confirmed_operation_ids") or []
            if str(value)
        }
        requested_ids = (
            {
                str(value).strip()
                for value in selected_operation_ids
                if str(value).strip()
            }
            if selected_operation_ids is not None
            else set()
        )
        all_matched_rows = [
            dict(item)
            for item in statement_import.get("matched_fee_rows") or []
            if str(item.get("confidence") or "") in BANK_FEE_IMPORTABLE_CONFIDENCES
            and (bool(item.get("import_allowed", True)) or item.get("operation_status") == "already_imported")
        ]
        rows_by_operation_id = {
            str(item.get("semantic_operation_id") or ""): item
            for item in all_matched_rows
            if str(item.get("semantic_operation_id") or "")
        }
        rows_by_logical_id: defaultdict[str, set[str]] = defaultdict(set)
        for item in all_matched_rows:
            logical_id = str(item.get("logical_fee_id") or "")
            operation_id = str(item.get("semantic_operation_id") or "")
            if logical_id and operation_id:
                rows_by_logical_id[logical_id].add(operation_id)
        requested_operation_ids: set[str] = set()
        unknown_ids: list[str] = []
        for selected_id in sorted(requested_ids):
            if selected_id in rows_by_operation_id:
                logical_id = str(
                    rows_by_operation_id[selected_id].get("logical_fee_id") or ""
                )
                requested_operation_ids.update(
                    rows_by_logical_id.get(logical_id) or {selected_id}
                )
            elif selected_id in rows_by_logical_id:
                requested_operation_ids.update(rows_by_logical_id[selected_id])
            else:
                unknown_ids.append(selected_id)
        if unknown_ids:
            raise ValueError(
                "selected bank statement operations are not present in the exact preview: "
                + ",".join(unknown_ids)
            )
        if not requested_operation_ids:
            raise ValueError("Выберите банковские комиссии для подтверждения.")
        existing_references = self._existing_bank_fee_operation_index(supplier_order_id)
        for operation_id in requested_operation_ids:
            ref = _statement_reference_identity(rows_by_operation_id[operation_id])
            if existing_references.get(ref, set()) - {operation_id}:
                raise ValueError("Сумма или реквизиты ранее сохранённой банковской строки изменились. Сверьте выписку.")
        already = set()
        for assignment in self.runtime.list_supplier_bank_operation_assignments():
            operation_id = assignment["semantic_operation_id"]
            if operation_id not in requested_operation_ids:
                continue
            anchor = _mapping_or_json(assignment.get("raw") or assignment.get("raw_json")).get("matched_anchor_document_id")
            if anchor != rows_by_operation_id[operation_id].get("matched_anchor_document_id"):
                raise ValueError("Эта комиссия уже подтверждена по другому ПП.")
            already.add(operation_id)
        if requested_operation_ids and already == requested_operation_ids:
            # Concurrent previews can refer to the same debit through different orders.
            # Return the actual saved source and resume its own downstream work.
            if not document.get("expense_lines"):
                assignment = next(a for a in self.runtime.list_supplier_bank_operation_assignments()
                                  if a["semantic_operation_id"] in already)
                stored = self.runtime.load_supplier_financial_document(supplier_order_id=assignment["supplier_order_id"], document_id=assignment["financial_document_id"])
                if stored and stored.get("parse_status") == "confirmed":
                    document = stored
                    supplier_order_id = assignment["supplier_order_id"]
        elif not expected_revision or current_revision != expected_revision:
            raise ValueError("stale bank fee preview: payment or document revision changed")
        matched_rows = [
            rows_by_operation_id[operation_id]
            for operation_id in sorted(requested_operation_ids - confirmed_operation_ids - already)
            if not bool(rows_by_operation_id[operation_id].get("already_imported"))
        ]
        if not matched_rows:
            payload = self._saved_document_payload(supplier_order_id, document)
            payload["idempotent"] = True
            payload["already_added"] = True
            confirmed_cny_rows = _confirmed_cny_fee_rows(document)
            payload["cny_fee_rows_for_ledger"] = (
                confirmed_cny_rows
                if defer_downstream and cny_document_factory is None
                else []
            )
            payload["cny_ledger_replay_required"] = bool(
                confirmed_cny_rows and cny_document_factory is not None
            )
            if not defer_downstream:
                payload.update(
                    self._resume_saved_preparation(supplier_order_id)
                )
            return payload
        now = self.timestamp_factory()
        newly_confirmed_ids = {
            str(item.get("semantic_operation_id") or "") for item in matched_rows
        }
        confirmed_operation_ids.update(newly_confirmed_ids)
        updated_preview_rows = [
            {
                **item,
                "operation_status": (
                    "already_imported"
                    if str(item.get("semantic_operation_id") or "")
                    in confirmed_operation_ids
                    else item.get("operation_status") or "new"
                ),
                "already_imported": (
                    str(item.get("semantic_operation_id") or "")
                    in confirmed_operation_ids
                ),
            }
            for item in statement_import.get("matched_fee_rows") or []
        ]
        updated_import = {
            **statement_import,
            "matched_fee_rows": updated_preview_rows,
            "logical_fee_groups": _logical_fee_group_states(
                [
                    dict(item)
                    for item in statement_import.get("logical_fee_groups") or []
                ],
                updated_preview_rows,
            ),
            "confirmed_at": now,
            "confirmed_fee_count": len(confirmed_operation_ids),
            "confirmed_operation_ids": sorted(confirmed_operation_ids),
        }
        completion_candidate = {
            **document,
            "parse_status": FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
            "normalized_parse": {
                **normalized,
                "statement_import": updated_import,
            },
        }
        updated_import["import_status"] = (
            BANK_FEE_IMPORT_STATUS_CONFIRMED
            if _bank_fee_statement_import_evidence_complete(
                completion_candidate,
                allow_empty_legacy_confirmation=False,
            )
            else BANK_FEE_IMPORT_STATUS_CONFIRMED_PARTIAL
        )
        updated_document = {
            **document,
            "updated_at": now,
            "parse_status": FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
            "normalized_parse": {**normalized, "statement_import": updated_import},
            "warnings": _dedupe_strings(_string_list(document.get("warnings"))),
            "errors": _dedupe_strings(_string_list(document.get("errors"))),
        }
        existing_expense_lines = [
            dict(item) for item in document.get("expense_lines") or []
        ]
        expense_lines = existing_expense_lines + [
            _bank_fee_expense_line_for_storage(
                row,
                supplier_order_id=supplier_order_id,
                document_id=document_id,
                sort_order=len(existing_expense_lines) + index,
            )
            for index, row in enumerate(matched_rows, start=1)
        ]
        newly_confirmed_cny_rows = [
            item
            for item in _confirmed_cny_fee_rows(
                {**updated_document, "expense_lines": expense_lines}
            )
            if str(item.get("semantic_operation_id") or "")
            in newly_confirmed_ids
        ]
        atomic_cny_documents = (
            [
                dict(cny_document_factory(row, updated_document))
                for row in newly_confirmed_cny_rows
            ]
            if cny_document_factory is not None
            else []
        )
        saved = self.runtime.save_supplier_financial_document(
            document=updated_document,
            expense_lines=expense_lines,
            bank_operation_assignments=[
                {
                    "semantic_operation_id": str(
                        row.get("semantic_operation_id") or ""
                    ),
                    "logical_fee_id": str(row.get("logical_fee_id") or ""),
                    "raw": row,
                }
                for row in matched_rows
            ],
            cny_documents=atomic_cny_documents,
        )
        cleanup_error = ""
        try:
            self._bank_fee_preview_path(document_id).unlink(missing_ok=True)
        except OSError as exc:
            cleanup_error = str(exc).replace("\n", " ")[:500]
        payload = self._saved_document_payload(supplier_order_id, saved)
        if cleanup_error:
            payload["preview_cleanup_pending"] = True
            payload["preview_cleanup_error"] = cleanup_error
        payload["idempotent"] = False
        payload["already_added"] = False
        payload["cny_fee_rows_for_ledger"] = (
            newly_confirmed_cny_rows
            if cny_document_factory is None
            else []
        )
        payload["cny_ledger_replay_required"] = bool(atomic_cny_documents)
        if not defer_downstream:
            payload.update(
                self._resume_saved_preparation(supplier_order_id)
            )
        return payload

    def finalize_bank_fee_statement_import(
        self, supplier_order_id: str, document_id: str,
    ) -> dict[str, Any]:
        """Resume the source-owned continuation without submitting the document again."""
        if self.runtime.load_supplier_financial_document(supplier_order_id=supplier_order_id, document_id=document_id) is None:
            raise ValueError(f"financial document not found: {document_id}")
        from packages.application.supplier_preparation_intents import ensure_explicit_document_continuation

        covered = ensure_explicit_document_continuation(self.runtime, supplier_order_id, document_id)
        return self._resume_saved_preparation(supplier_order_id, prepared_result=covered)

    def _resume_saved_preparation(self, supplier_order_id: str, *, prepared_result: dict[str, Any] | None = None) -> dict[str, Any]:
        from packages.application.supplier_preparation_intents import resume_supplier_preparation

        from packages.application.operator_supplier_financial import active
        if active() is not None:
            return {'operation_applied': True, 'readback_confirmed': True, 'status': 'pending', 'http_status': 202,
                    'pending_phase': 'derived_replay', 'message': 'Документ сохранён. Ожидает обработки.'}
        result = prepared_result if prepared_result is not None else resume_supplier_preparation(self.runtime, supplier_order_id)
        from packages.application.supplier_payment_parts import related_owners
        from packages.application.registry_upload_db_backed_runtime import _connect
        with _connect(self.runtime.db_path) as conn:
            other_orders = sorted(related_owners(conn, supplier_order_id) - {supplier_order_id})
        recipients = {supplier_order_id: result}
        for order in other_orders:
            recipients[order] = resume_supplier_preparation(self.runtime, order)
        pending = next((value for value in recipients.values() if value.get("status") == "pending"), result)
        outcome = {
            "operation_applied": True,
            "cny_ledger_replay": result.get("cny_ledger_replay", {}),
            "cny_documents_archived": result.get("cny_documents_archived", []),
            "cny_documents_status_changed": result.get("cny_documents_status_changed", []),
            "warehouse_targeted_recalculation": pending,
            **({"invoice_preparation": recipients} if other_orders else {}),
            "own_product_capital": result.get("own_product_capital", {}),
            "own_product_capital_preparation": result.get("own_product_capital_preparation", {}),
        }
        if pending.get("status") == "pending":
            outcome.update({"status": "pending", "http_status": 202, "readback_confirmed": True,
                            "retryable": bool(pending.get("retryable", True)), "pending_phase": "derived_replay",
                            "message": "Документ сохранён. Связанный пересчёт ожидает обработки.",
                            "durable_retry_identity": {key: pending[key] for key in ("stable_source_id", "source_revision") if pending.get(key)}})
        return outcome

    def _saved_document_payload(self, supplier_order_id: str, document: Mapping[str, Any]) -> dict[str, Any]:
        try:
            return self.get_document(supplier_order_id, str(document["document_id"]))
        except Exception as exc:
            return {**self._with_download_path(document), "operation_applied": True,
                    "readback_pending": True, "readback_error": str(exc).replace("\n", " ")[:500]}

    def _bank_fee_preview_revision(
        self,
        supplier_order_id: str,
        *,
        statement_file_sha256: str,
        exclude_document_id: str,
    ) -> str:
        shipment = self.runtime.load_supplier_shipment(supplier_order_id) or {}
        material = {
            "shipment": {
                key: (shipment.get("header") or {}).get(key)
                for key in (
                    "shipment_id",
                    "invoice_no",
                    "invoice_date",
                    "updated_at",
                )
            },
            "statement_file_sha256": str(statement_file_sha256 or ""),
            "documents": [
                {
                    "document_id": str(item.get("document_id") or ""),
                    "updated_at": str(item.get("updated_at") or ""),
                    "parse_status": str(item.get("parse_status") or ""),
                    "file_sha256": str(item.get("file_sha256") or ""),
                }
                for item in self.runtime.list_supplier_financial_documents(
                    supplier_order_id
                )
                if str(item.get("document_id") or "") != exclude_document_id
            ],
            "account_payment_anchors": self._supplier_order_payment_documents(supplier_order_id, all_orders=True),
            "cny_payment_documents": [
                {
                    "document_id": str(item.get("document_id") or ""),
                    "updated_at": str(item.get("updated_at") or ""),
                    "status": str(item.get("status") or ""),
                    "file_sha256": str(item.get("file_sha256") or ""),
                    "natural_key": str(item.get("natural_key") or ""),
                    "linked_financial_document_id": str(
                        item.get("linked_financial_document_id") or ""
                    ),
                    "operation_date": str(item.get("operation_date") or ""),
                    "operation_datetime": str(
                        item.get("operation_datetime") or ""
                    ),
                    "document_number": str(
                        item.get("document_number") or ""
                    ),
                    "cny_amount": str(item.get("cny_amount") or ""),
                    "parsed_payload": dict(
                        item.get("parsed_payload") or {}
                    ),
                }
                for item in self.runtime.list_cny_documents()
                if (
                    str(item.get("document_type") or "")
                    == CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT
                    and str(item.get("source_order_id") or "").strip()
                    == str(supplier_order_id or "").strip()
                )
            ],
        }
        return "sha256:" + hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def get_document(self, supplier_order_id: str, document_id: str) -> dict[str, Any]:
        self._ensure_supplier_order(supplier_order_id)
        document = self.runtime.load_supplier_financial_document(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
        )
        if document is None:
            raise ValueError(f"financial document not found: {document_id}")
        document = self._refresh_saved_document_parse(document)
        shipment = _supplier_order_shipment_with_linked_contract(self.runtime, self.runtime.load_supplier_shipment(supplier_order_id) or {})
        matched_document = apply_supplier_order_document_match(self._with_download_path(document), shipment)
        documents = [matched_document]
        lines = self._with_cny_fee_equivalents(list(document.get("expense_lines") or []))
        payload = matched_document
        payload["expense_lines"] = lines
        payload["summary"] = self._with_canonical_exact_cost(
            supplier_order_id,
            build_financial_summary(documents, lines, shipment=shipment),
        )
        return payload

    def upload_document(
        self,
        supplier_order_id: str,
        *,
        file_bytes: bytes,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        manual_payment_date: str | None = None,
        manual_payment_date_actor: str | None = None,
        selected_result_ids: Iterable[str] | None = None,
        expected_result_ids: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        self._ensure_supplier_order(supplier_order_id)
        if not file_bytes:
            raise ValueError("financial document upload file is empty")
        filename = _safe_filename(uploaded_filename or "financial-document.pdf")
        if Path(filename).suffix.lower() not in FINANCIAL_DOCUMENT_ALLOWED_EXTENSIONS:
            raise ValueError("financial document upload must be a PDF, XLS or XLSX file")
        content_type = _financial_document_content_type(filename, uploaded_content_type)
        now = self.timestamp_factory()
        document_id = "fdoc_" + uuid4().hex
        file_sha256 = hashlib.sha256(file_bytes).hexdigest()
        parsed = parse_financial_document_upload(
            file_bytes,
            filename=filename,
            text_extractor=self.pdf_text_extractor,
        )
        normalized = dict(parsed.get("normalized_parse") or {})
        raw_parse = dict(parsed.get("raw_parse") or {})
        warnings = _string_list(parsed.get("warnings"))
        errors = _string_list(parsed.get("errors"))
        expense_lines = [dict(item) for item in parsed.get("expense_lines") or []]
        preview_results = _financial_document_preview_results(parsed)
        current_result_ids = {
            str(item.get("result_id") or "") for item in preview_results
        } - {""}
        if expected_result_ids is not None and current_result_ids != {
            str(item or "").strip() for item in expected_result_ids if str(item or "").strip()
        }:
            raise ValueError("parser preview results changed before confirmation; request a new preview")
        selected_ids = (
            current_result_ids
            if selected_result_ids is None
            else {str(item or "").strip() for item in selected_result_ids if str(item or "").strip()}
        )
        if selected_ids - current_result_ids:
            raise ValueError("selected preview result is not present in the parsed document")
        expense_result_ids = {
            int(item.get("expense_line_index") or 0): str(item.get("result_id") or "")
            for item in preview_results
            if int(item.get("expense_line_index") or 0) > 0
        }
        if expense_result_ids:
            expense_lines = [
                line
                for index, line in enumerate(expense_lines, start=1)
                if expense_result_ids.get(index) in selected_ids
            ]
        normalized["preview_selection"] = {
            "selected_result_ids": sorted(selected_ids),
            "unselected_result_ids": sorted(current_result_ids - selected_ids),
            "result_count": len(current_result_ids),
        }
        raw_parse["preview_results"] = preview_results
        if str(normalized.get("document_type") or "") == FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION:
            missing_non_date = [
                field
                for field in ("currency", "transfer_amount", "ordering_customer", "beneficiary_customer")
                if not normalized.get(field)
            ]
            if missing_non_date:
                raise ValueError(
                    "payment document rejected before durable save; parser did not recognize: "
                    + ", ".join(missing_non_date)
                )
            parsed_date = str(normalized.get("document_date") or "").strip()
            manual_date = str(manual_payment_date or "").strip()
            if not parsed_date and not manual_date:
                return {
                    "contract_name": "sheet_vitrina_v1_supplier_financial_documents",
                    "status": "payment_date_required",
                    "preview_required": True,
                    "durable_saved": False,
                    "manual_field": "payment_date",
                    "message": "Дата платежа не распознана. Укажите и подтвердите дату платежа.",
                    "normalized_parse": normalized,
                    "warnings": _dedupe_strings(warnings),
                }
            if manual_date:
                normalized_date = _optional_iso_date(manual_date)
                if not normalized_date:
                    raise ValueError("manual payment_date must be YYYY-MM-DD")
                normalized["document_date"] = normalized_date
                normalized["payment_date_provenance"] = {
                    "source": "manual_operator_confirmation",
                    "actor": str(manual_payment_date_actor or "").strip(),
                    "confirmed_at": self.timestamp_factory(),
                }
            else:
                normalized["payment_date_provenance"] = {"source": "parsed_document"}
            parsed = {**dict(parsed), "normalized_parse": normalized}
        rate_result = self._rate_for_document(normalized)
        if rate_result is not None:
            normalized["cbr_usd_rate"] = _rate_result_to_dict(rate_result)
            if rate_result.status != FX_RATE_STATUS_OK:
                warnings.append(f"CBR USD rate is pending or missing for {rate_result.requested_date}")
            else:
                _apply_usd_rate_to_parse(normalized, expense_lines, rate_result.rate_value)
        parse_status = _parse_status_for_payload(parsed, warnings, errors, rate_result)
        if parse_status == FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR and not errors:
            errors.append("financial document parser did not recognize a supported MVP document type")
        stored_file_path = self._write_document_file(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
            filename=filename,
            body=file_bytes,
        )
        document = {
            "document_id": document_id,
            "supplier_order_id": supplier_order_id,
            "document_type": normalized.get("document_type") or "",
            "original_filename": filename,
            "stored_file_path": stored_file_path,
            "file_content_type": content_type,
            "file_sha256": file_sha256,
            "uploaded_at": now,
            "updated_at": now,
            "parse_status": parse_status,
            "vendor": normalized.get("vendor") or "",
            "document_number": normalized.get("document_number") or normalized.get("invoice_number") or normalized.get("declaration_number") or normalized.get("document_title") or "",
            "document_date": normalized.get("document_date") or normalized.get("invoice_date") or normalized.get("quote_date") or normalized.get("declaration_date") or "",
            "currency": normalized.get("currency") or "",
            "total_amount": _decimal_to_float(_parse_decimal(normalized.get("total_amount"))),
            "total_amount_rub": _decimal_to_float(_parse_decimal(normalized.get("total_amount_rub"))),
            "vat_rate": _decimal_to_float(_parse_decimal(normalized.get("vat_rate"))),
            "vat_amount_rub": _decimal_to_float(_parse_decimal(normalized.get("vat_amount_rub"))),
            "due_date": normalized.get("due_date") or "",
            "route": normalized.get("route") or "",
            "contract_ref": normalized.get("contract_ref") or normalized.get("contract") or "",
            "cbr_usd_rate_requested_date": rate_result.requested_date if rate_result else "",
            "cbr_usd_rate_effective_date": rate_result.effective_date if rate_result else "",
            "cbr_usd_rate_value": _decimal_to_float(rate_result.rate_value if rate_result else None),
            "rate_source": rate_result.source if rate_result else "",
            "rate_source_status": rate_result.status if rate_result else "",
            "raw_parse": raw_parse,
            "normalized_parse": normalized,
            "parser_version": parsed.get("parser_version") or FINANCIAL_DOCUMENT_PARSER_VERSION,
            "warnings": _dedupe_strings(warnings),
            "errors": _dedupe_strings(errors),
        }
        shipment = _supplier_order_shipment_with_linked_contract(self.runtime, self.runtime.load_supplier_shipment(supplier_order_id) or {})
        document = apply_supplier_order_document_match(document, shipment)
        stored_lines = []
        for index, line in enumerate(expense_lines, start=1):
            stored_line = _expense_line_for_storage(
                line,
                supplier_order_id=supplier_order_id,
                document_id=document_id,
                sort_order=index,
            )
            stored_lines.append(stored_line)
        try:
            saved = self.runtime.save_supplier_financial_document(
                document=document,
                expense_lines=stored_lines,
            )
        except Exception:
            self._delete_owned_document_file(document)
            raise
        payload = self._saved_document_payload(supplier_order_id, saved)
        if str(document.get("document_type") or "") in COST_AFFECTING_DOCUMENT_TYPES:
            payload.update(self._resume_saved_preparation(supplier_order_id))
        return payload

    def update_document_status(self, supplier_order_id: str, document_id: str, parse_status: str) -> dict[str, Any]:
        self._ensure_supplier_order(supplier_order_id)
        normalized = str(parse_status or "").strip()
        if normalized not in FINANCIAL_DOCUMENT_PARSE_STATUSES:
            raise ValueError("unsupported financial document parse_status")
        document = self.runtime.update_supplier_financial_document_status(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
            parse_status=normalized,
            updated_at=self.timestamp_factory(),
        )
        payload = self._saved_document_payload(supplier_order_id, document)
        if str(document.get("document_type") or "") in COST_AFFECTING_DOCUMENT_TYPES:
            payload.update(self._resume_saved_preparation(supplier_order_id))
        return payload

    def delete_document(self, supplier_order_id: str, document_id: str) -> dict[str, Any]:
        self._ensure_supplier_order(supplier_order_id)
        document = self.runtime.load_supplier_financial_document(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
        )
        if document is None:
            raise ValueError(f"financial document not found: {document_id}")
        archived = self.runtime.update_supplier_financial_document_status(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
            parse_status=FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED,
            updated_at=self.timestamp_factory(),
        )
        payload = {
            "contract_name": "sheet_vitrina_v1_supplier_financial_documents",
            "status": "ok",
            "supplier_order_id": supplier_order_id,
            "document_id": document_id,
            "deleted": False,
            "archived": True,
            "parse_status": FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED,
            "audit_record_retained": True,
            "file_deleted": False,
            "document": self._with_download_path(archived),
        }
        if str(document.get("document_type") or "") in COST_AFFECTING_DOCUMENT_TYPES:
            payload.update(self._resume_saved_preparation(supplier_order_id))
        return payload

    def _reset_own_capital_expense_certification(self, supplier_order_id: str) -> None:
        from packages.application.own_product_capital import OwnProductCapitalBlock

        OwnProductCapitalBlock(
            runtime=self.runtime,
            timestamp_factory=self.timestamp_factory,
        ).set_expenses_certification(
            shipment_id=supplier_order_id,
            expenses_complete=False,
            recalculate=False,
        )

    def _remove_own_capital_expense_events(
        self, financial_document_id: str
    ) -> dict[str, Any]:
        from packages.application.own_product_capital import OwnProductCapitalBlock

        return OwnProductCapitalBlock(
            runtime=self.runtime,
            timestamp_factory=self.timestamp_factory,
        ).remove_financial_document_expenses(
            financial_document_id,
            recalculate=False,
        )

    def _recalculate_own_capital_preparation(
        self,
        *,
        drain_projection: bool,
    ) -> dict[str, Any]:
        from packages.application.own_product_capital import OwnProductCapitalBlock

        try:
            result = OwnProductCapitalBlock(
                runtime=self.runtime,
                timestamp_factory=self.timestamp_factory,
            ).recalculate(drain_projection=drain_projection)
            return {
                "status": "ok",
                "daily_rows_changed": result.daily_rows_changed,
                "run_fingerprint": result.fingerprint,
            }
        except Exception as exc:  # noqa: BLE001 - source rows are already durable.
            return {
                "status": "replay_error",
                "presentation_status": "Ошибка пересчёта",
                "pending_phase": "derived_replay",
                "error": str(exc).replace("\n", " ")[:500],
            }

    def _enqueue_functional_recalculation(
        self,
        supplier_order_id: str,
        *,
        source_id: str,
        source_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        from packages.application.warehouse_functional import (
            enqueue_warehouse_targeted_recalculation,
        )

        shipment = self.runtime.load_supplier_shipment(supplier_order_id) or {}
        header = dict(shipment.get("header") or {})
        nm_ids = [
            int(line.get("internal_nm_id") or 0)
            for line in shipment.get("lines") or []
            if int(line.get("internal_nm_id") or 0) > 0
        ]
        revision = "sha256:" + hashlib.sha256(
            json.dumps(
                dict(source_payload),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        try:
            from packages.application.warehouse_functional import (
                load_supplier_line_cost_breakdown,
            )

            current_breakdown = load_supplier_line_cost_breakdown(
                runtime=self.runtime,
                shipment_id=supplier_order_id,
            )
            revision = str(
                current_breakdown.get("source_fingerprint") or revision
            )
        except Exception:
            # Saving the expense remains independent; the bounded fallback
            # revision still queues a replay and exposes any read blocker.
            pass
        effective_date = str(
            source_payload.get("document_date")
            or (source_payload.get("document") or {}).get("document_date")
            or header.get("invoice_date")
            or self.timestamp_factory()
        )[:10]
        stable_source_id = f"supplier_costs:{supplier_order_id}"
        try:
            return enqueue_warehouse_targeted_recalculation(
                runtime=self.runtime,
                stable_source_id=stable_source_id,
                source_revision=revision,
                effective_date=effective_date,
                affected_nm_ids=nm_ids,
                requested_at=self.timestamp_factory(),
            )
        except Exception as exc:  # noqa: BLE001 - the confirmed cost row must remain saved.
            return {
                "status": "replay_error",
                "presentation_status": "Ошибка пересчёта",
                "stable_source_id": stable_source_id,
                "source_revision": revision,
                "affected_nm_ids": sorted(set(nm_ids)),
                "error": str(exc).replace("\n", " ")[:500],
            }

    def _materialize_own_capital_expense_events(
        self, supplier_order_id: str
    ) -> dict[str, Any]:
        from packages.application.own_product_capital import OwnProductCapitalBlock

        return OwnProductCapitalBlock(
            runtime=self.runtime,
            timestamp_factory=self.timestamp_factory,
        ).materialize_persisted_expense_events(
            shipment_id=supplier_order_id,
            recalculate=False,
        )

    def download_document_file(self, supplier_order_id: str, document_id: str) -> tuple[bytes, str, str]:
        self._ensure_supplier_order(supplier_order_id)
        document = self.runtime.load_supplier_financial_document(
            supplier_order_id=supplier_order_id,
            document_id=document_id,
        )
        if document is None:
            raise ValueError(f"financial document not found: {document_id}")
        file_path = self._resolve_runtime_file(str(document.get("stored_file_path") or ""))
        if not file_path.exists() or not file_path.is_file():
            raise ValueError(f"financial document file is missing: {document_id}")
        return (
            file_path.read_bytes(),
            str(document.get("original_filename") or "financial-document.pdf"),
            str(document.get("file_content_type") or FINANCIAL_DOCUMENT_CONTENT_TYPE),
        )

    def _rate_for_document(self, normalized: Mapping[str, Any]) -> UsdRateResult | None:
        document_type = str(normalized.get("document_type") or "")
        if document_type == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE:
            requested_date = str(normalized.get("quote_date") or normalized.get("document_date") or "")
        elif document_type == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE:
            requested_date = str(normalized.get("invoice_date") or normalized.get("document_date") or "")
        else:
            return None
        return self.usd_rate_provider.get_usd_rate(requested_date)

    def _refresh_saved_document_parses(self, documents: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return [self._refresh_saved_document_parse(document) for document in documents]

    def _refresh_saved_document_parse(self, document: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(document)
        if not self._saved_document_needs_parse_refresh(payload):
            return payload
        stored_file_path = str(payload.get("stored_file_path") or "").strip()
        original_filename = str(payload.get("original_filename") or "financial-document.pdf").strip() or "financial-document.pdf"
        try:
            file_path = self._resolve_runtime_file(stored_file_path)
            file_bytes = file_path.read_bytes()
        except OSError:
            return payload
        except ValueError:
            return payload
        parsed = parse_financial_document_pdf(
            file_bytes,
            filename=original_filename,
            text_extractor=self.pdf_text_extractor,
        )
        normalized = dict(parsed.get("normalized_parse") or {})
        existing_type = str(payload.get("document_type") or "")
        parsed_type = str(normalized.get("document_type") or "")
        if not parsed_type or (existing_type and parsed_type != existing_type):
            return payload
        warnings = _string_list(parsed.get("warnings"))
        errors = _string_list(parsed.get("errors"))
        expense_lines = [dict(item) for item in parsed.get("expense_lines") or []]
        rate_result = self._rate_for_document(normalized)
        if rate_result is not None:
            normalized["cbr_usd_rate"] = _rate_result_to_dict(rate_result)
            if rate_result.status != FX_RATE_STATUS_OK:
                warnings.append(f"CBR USD rate is pending or missing for {rate_result.requested_date}")
            else:
                _apply_usd_rate_to_parse(normalized, expense_lines, rate_result.rate_value)
        parse_status = _parse_status_for_payload(parsed, warnings, errors, rate_result)
        if parse_status == FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR:
            return payload
        existing_status = str(payload.get("parse_status") or "")
        if existing_status == FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED:
            parse_status = FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED
        now = self.timestamp_factory()
        document_id = str(payload.get("document_id") or "")
        supplier_order_id = str(payload.get("supplier_order_id") or "")
        updated_document = {
            **payload,
            "document_type": parsed_type,
            "updated_at": now,
            "parse_status": parse_status,
            "vendor": normalized.get("vendor") or "",
            "document_number": normalized.get("document_number") or normalized.get("invoice_number") or normalized.get("declaration_number") or "",
            "document_date": normalized.get("document_date") or normalized.get("invoice_date") or normalized.get("quote_date") or normalized.get("declaration_date") or "",
            "currency": normalized.get("currency") or "",
            "total_amount": _decimal_to_float(_parse_decimal(normalized.get("total_amount"))),
            "total_amount_rub": _decimal_to_float(_parse_decimal(normalized.get("total_amount_rub"))),
            "vat_rate": _decimal_to_float(_parse_decimal(normalized.get("vat_rate"))),
            "vat_amount_rub": _decimal_to_float(_parse_decimal(normalized.get("vat_amount_rub"))),
            "due_date": normalized.get("due_date") or "",
            "route": normalized.get("route") or "",
            "contract_ref": normalized.get("contract_ref") or normalized.get("contract") or "",
            "cbr_usd_rate_requested_date": rate_result.requested_date if rate_result else "",
            "cbr_usd_rate_effective_date": rate_result.effective_date if rate_result else "",
            "cbr_usd_rate_value": _decimal_to_float(rate_result.rate_value if rate_result else None),
            "rate_source": rate_result.source if rate_result else "",
            "rate_source_status": rate_result.status if rate_result else "",
            "raw_parse": dict(parsed.get("raw_parse") or {}),
            "normalized_parse": normalized,
            "parser_version": parsed.get("parser_version") or FINANCIAL_DOCUMENT_PARSER_VERSION,
            "warnings": _dedupe_strings(warnings),
            "errors": _dedupe_strings(errors),
        }
        shipment = _supplier_order_shipment_with_linked_contract(
            self.runtime,
            self.runtime.load_supplier_shipment(supplier_order_id) or {},
        )
        updated_document = apply_supplier_order_document_match(
            updated_document,
            shipment,
        )
        stored_lines = [
            _expense_line_for_storage(
                line,
                supplier_order_id=supplier_order_id,
                document_id=document_id,
                sort_order=index,
            )
            for index, line in enumerate(expense_lines, start=1)
        ]
        return self.runtime.save_supplier_financial_document(
            document=updated_document,
            expense_lines=stored_lines,
        )

    def _saved_document_needs_parse_refresh(self, document: Mapping[str, Any]) -> bool:
        # These rows contain an explicitly conserved share of an immutable
        # original. Re-reading that original as one owner's full cost would
        # duplicate the expense. Malformed allocation evidence fails closed.
        from packages.application.supplier_shared_document_allocation import is_allocated_document
        if is_allocated_document(document):
            return False
        if str(document.get("parse_status") or "") == FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED:
            return False
        document_type = str(document.get("document_type") or "")
        if not str(document.get("stored_file_path") or "").strip():
            return False
        normalized = dict(document.get("normalized_parse") or {})
        if document_type == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION:
            if _positive_decimal(normalized.get("customs_gross_weight_kg") or normalized.get("gross_weight_kg")) is None:
                return True
            if _positive_decimal(normalized.get("total_customs_value_rub")) is None:
                return True
        elif document_type == FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION:
            if _bank_transfer_missing_critical_fields(normalized):
                return True
        elif document_type == FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT:
            if any(not normalized.get(field) for field in BANK_CONTROL_REFRESH_FIELDS):
                return True
            if "payment_operations" not in normalized:
                return True
        elif document_type == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE:
            return (
                _positive_decimal(normalized.get("estimated_cargo_value_usd")) is None
                and str(document.get("parser_version") or "") != FINANCIAL_DOCUMENT_PARSER_VERSION
            )
        else:
            return False
        if str(document.get("parser_version") or "") != FINANCIAL_DOCUMENT_PARSER_VERSION:
            return True
        return False

    def _find_existing_bank_fee_statement(self, supplier_order_id: str, file_sha256: str) -> dict[str, Any] | None:
        if not file_sha256:
            return None
        for document in self.runtime.list_supplier_financial_documents(supplier_order_id):
            if (
                str(document.get("document_type") or "") == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
                and str(document.get("file_sha256") or "") == file_sha256
            ):
                loaded = self.runtime.load_supplier_financial_document(
                    supplier_order_id=supplier_order_id,
                    document_id=str(document.get("document_id") or ""),
                )
                return loaded or document
        return None

    def _bank_fee_source_paths(self, source_sha256: str) -> tuple[Path, Path]:
        source_dir = (
            self.runtime.runtime_dir
            / "supplier_financial_sources"
            / "sha256"
            / source_sha256[:2]
            / source_sha256
        )
        return source_dir / "source.pdf", source_dir / "parse.json"

    def _cached_bank_fee_source_parse(
        self,
        source_sha256: str,
    ) -> dict[str, Any] | None:
        _source_path, parse_path = self._bank_fee_source_paths(source_sha256)
        if parse_path.is_file():
            cached = json.loads(parse_path.read_text(encoding="utf-8"))
            if (
                str(cached.get("source_sha256") or "") != source_sha256
                or not isinstance(cached.get("parsed"), Mapping)
            ):
                raise ValueError(
                    "content-addressed bank statement parse cache mismatch"
                )
            return dict(cached["parsed"])
        source = self.runtime.load_supplier_financial_source(source_sha256)
        if source is None:
            return None
        normalized = dict(source.get("normalized_parse") or {})
        if (
            str(normalized.get("document_type") or "")
            != FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
        ):
            return None
        normalized.pop("statement_import", None)
        return {
            "parser_version": str(source.get("parser_version") or ""),
            "raw_parse": dict(source.get("raw_parse") or {}),
            "normalized_parse": normalized,
            "warnings": [],
            "errors": [],
        }

    def _bank_fee_preview_path(self, document_id: str) -> Path:
        preview_dir = self.runtime.runtime_dir / "supplier_financial_previews"
        preview_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return preview_dir / f"{document_id}.json"

    def _load_bank_fee_preview(self, document_id: str) -> dict[str, Any] | None:
        path = self._bank_fee_preview_path(document_id)
        if not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if str(payload.get("document_id") or "") != document_id:
            raise ValueError("bank statement preview identity mismatch")
        if _confirmation_is_expired(
            str(payload.get("expires_at") or ""),
            self.timestamp_factory(),
        ):
            path.unlink(missing_ok=True)
            self._cleanup_bank_fee_source_if_orphan(
                str(payload.get("source_sha256") or "")
            )
            raise ValueError("bank statement preview expired; upload it again")
        document = payload.get("document")
        if not isinstance(document, Mapping):
            raise ValueError("bank statement preview payload is invalid")
        statement_import = dict(
            dict(document.get("normalized_parse") or {}).get(
                "statement_import"
            )
            or {}
        )
        if (
            str(statement_import.get("logical_grouping_version") or "")
            != BANK_FEE_LOGICAL_GROUPING_VERSION
        ):
            path.unlink(missing_ok=True)
            raise ValueError(
                "bank statement preview contract changed; upload it again"
            )
        return dict(document)

    def _find_bank_fee_preview(
        self,
        *,
        supplier_order_id: str,
        source_sha256: str,
    ) -> dict[str, Any] | None:
        preview_dir = self.runtime.runtime_dir / "supplier_financial_previews"
        if not preview_dir.is_dir():
            return None
        for path in sorted(preview_dir.glob("fdoc_*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if _confirmation_is_expired(
                    str(payload.get("expires_at") or ""),
                    self.timestamp_factory(),
                ):
                    path.unlink(missing_ok=True)
                    self._cleanup_bank_fee_source_if_orphan(
                        str(payload.get("source_sha256") or "")
                    )
                    continue
                if (
                    str(payload.get("supplier_order_id") or "")
                    == supplier_order_id
                    and str(payload.get("source_sha256") or "")
                    == source_sha256
                    and isinstance(payload.get("document"), Mapping)
                ):
                    document = dict(payload["document"])
                    statement_import = dict(
                        dict(document.get("normalized_parse") or {}).get(
                            "statement_import"
                        )
                        or {}
                    )
                    if (
                        str(
                            statement_import.get(
                                "logical_grouping_version"
                            )
                            or ""
                        )
                        != BANK_FEE_LOGICAL_GROUPING_VERSION
                    ):
                        path.unlink(missing_ok=True)
                        continue
                    if statement_import.get("target_revision") != self._bank_fee_preview_revision(supplier_order_id, statement_file_sha256=source_sha256, exclude_document_id=document["document_id"]):
                        continue
                    return document
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        return None

    def _cleanup_expired_bank_fee_previews(self) -> int:
        preview_dir = self.runtime.runtime_dir / "supplier_financial_previews"
        if not preview_dir.is_dir():
            return 0
        removed = 0
        for path in sorted(preview_dir.glob("fdoc_*.json"))[:250]:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if not _confirmation_is_expired(
                    str(payload.get("expires_at") or ""),
                    self.timestamp_factory(),
                ):
                    continue
                source_sha256 = str(payload.get("source_sha256") or "")
                path.unlink(missing_ok=True)
                removed += 1
                self._cleanup_bank_fee_source_if_orphan(source_sha256)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        return removed

    def _cleanup_bank_fee_source_if_orphan(self, source_sha256: str) -> None:
        if len(source_sha256) != 64:
            return
        if any(
            str(item.get("file_sha256") or "") == source_sha256
            for item in self.runtime.list_supplier_financial_documents_all()
        ):
            return
        preview_dir = self.runtime.runtime_dir / "supplier_financial_previews"
        for path in preview_dir.glob("fdoc_*.json") if preview_dir.is_dir() else []:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if str(payload.get("source_sha256") or "") == source_sha256:
                return
        source_path, parse_path = self._bank_fee_source_paths(source_sha256)
        source_root = (
            self.runtime.runtime_dir / "supplier_financial_sources" / "sha256"
        ).resolve()
        for path in (source_path, parse_path):
            resolved = path.resolve()
            if resolved.is_file() and _path_is_relative_to(resolved, source_root):
                resolved.unlink()
        try:
            source_path.parent.rmdir()
            source_path.parent.parent.rmdir()
        except OSError:
            pass

    @staticmethod
    def _write_private_bytes(path: Path, body: bytes) -> None:
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        descriptor = os.open(
            temporary,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            SupplierFinancialDocumentsBlock._fsync_directory(path.parent)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _fsync_directory_lineage(path: Path, *, stop: Path) -> None:
        current = path.resolve()
        boundary = stop.resolve()
        while True:
            SupplierFinancialDocumentsBlock._fsync_directory(current)
            if current == boundary:
                return
            if not current.is_relative_to(boundary):
                raise ValueError("durable financial path escapes runtime directory")
            current = current.parent

    @staticmethod
    def _write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        SupplierFinancialDocumentsBlock._write_private_bytes(
            path,
            (
                json.dumps(
                    dict(payload),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8"),
        )

    def _existing_bank_fee_operation_ids(
        self,
        supplier_order_id: str,
    ) -> set[str]:
        operation_ids = {
            str(item.get("semantic_operation_id") or "")
            for item in self.runtime.list_supplier_bank_operation_assignments()
            if str(item.get("semantic_operation_id") or "")
        }
        for line in self.runtime.list_supplier_financial_expense_lines(
            supplier_order_id
        ):
            raw = dict(line.get("raw") or {})
            operation_id = str(
                raw.get("semantic_operation_id")
                or dict(raw.get("row") or {}).get("semantic_operation_id")
                or ""
            ).strip()
            if operation_id:
                operation_ids.add(operation_id)
        return operation_ids

    def _existing_bank_fee_operation_index(
        self,
        supplier_order_id: str,
    ) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for assignment in self.runtime.list_supplier_bank_operation_assignments():
            raw = assignment.get("raw") or {}
            identity = _statement_reference_identity(raw.get("row") or raw)
            if identity:
                result.setdefault(identity, set()).add(assignment["semantic_operation_id"])
        for line in self.runtime.list_supplier_financial_expense_lines(
            supplier_order_id
        ):
            raw = dict(line.get("raw") or {})
            row = dict(raw.get("row") or {})
            operation_id = str(
                raw.get("semantic_operation_id")
                or row.get("semantic_operation_id")
                or ""
            ).strip()
            reference_identity = _statement_reference_identity(row)
            if operation_id and reference_identity:
                result.setdefault(reference_identity, set()).add(operation_id)
        return result

    def _supplier_order_payment_documents(self, supplier_order_id: str, *, all_orders=False) -> list[dict[str, Any]]:
        from packages.application import supplier_payment_parts as invoice_parts
        payments: list[dict[str, Any]] = []
        linked_financial_document_ids: set[str] = set()
        seen_payment_keys: set[str] = set()
        bank_documents = self.runtime.list_cny_documents() if hasattr(self.runtime, "list_cny_documents") else []
        shared = invoice_parts.anchors(bank_documents)
        financial_sources = (self.runtime.list_supplier_financial_documents_all() if all_orders and hasattr(self.runtime, "list_supplier_financial_documents_all")
                             else self.runtime.list_supplier_financial_documents(supplier_order_id))
        for document in financial_sources:
            if document.get("parse_status") == "excluded":
                continue
            if str(document.get("document_type") or "") != FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION:
                continue
            normalized = dict(document.get("normalized_parse") or {})
            if str(normalized.get("currency") or document.get("currency") or "").upper() != "CNY":
                continue
            payment = {
                "source": "financial_document",
                "invoice_owners": sorted(invoice_parts.owners(shared.get(document.get("document_id"), {})) or {str(document.get("supplier_order_id") or supplier_order_id)}),
                "document_id": str(document.get("document_id") or ""),
                "document_number": str(document.get("document_number") or normalized.get("document_number") or ""),
                "document_date": str(document.get("document_date") or normalized.get("document_date") or ""),
                "operation_datetime": _normalize_datetime(normalized.get("execution_time")),
                "cny_amount": normalized.get("transfer_amount") or document.get("total_amount"),
                "payment_details": str(normalized.get("payment_details") or ""),
                "contract_number": str(normalized.get("contract_number") or ""),
                "contract_date": str(normalized.get("contract_date") or ""),
                "invoice_number": str(normalized.get("invoice_number") or ""),
                "invoice_date": str(normalized.get("invoice_date") or ""),
                "mt103_ref": str(normalized.get("mt103_ref") or normalized.get("reference") or ""),
                "beneficiary_account": str(normalized.get("beneficiary_account") or ""),
            }
            linked_financial_document_ids.add(str(payment.get("document_id") or ""))
            seen_payment_keys.add(_supplier_payment_dedupe_key(payment))
            payments.append(payment)
        if hasattr(self.runtime, "list_cny_documents"):
            for document in bank_documents:
                eligible = invoice_parts.owners(document) or {str(document.get("source_order_id") or "")}
                if (
                    str(document.get("document_type") or "") != CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT
                    or document.get("status") == "excluded" or not any(eligible)
                    or (not all_orders and supplier_order_id not in eligible)
                ):
                    continue
                linked_financial_document_id = str(document.get("linked_financial_document_id") or "").strip()
                if linked_financial_document_id and linked_financial_document_id in linked_financial_document_ids:
                    continue
                normalized = dict(document.get("parsed_payload") or {})
                payment = {
                    "source": "cny_ledger_document",
                    "invoice_owners": sorted(eligible),
                    "document_id": str(document.get("document_id") or ""),
                    "document_number": str(document.get("document_number") or normalized.get("document_number") or ""),
                    "document_date": str(document.get("operation_date") or normalized.get("document_date") or ""),
                    "operation_datetime": _normalize_datetime(
                        document.get("operation_datetime") or normalized.get("operation_datetime") or normalized.get("execution_time")
                    ),
                    "cny_amount": normalized.get("cny_amount") or normalized.get("transfer_amount") or document.get("cny_amount"),
                    "payment_details": str(normalized.get("payment_details") or ""),
                    "contract_number": str(normalized.get("contract_number") or ""),
                    "contract_date": str(normalized.get("contract_date") or ""),
                    "invoice_number": str(normalized.get("invoice_number") or ""),
                    "invoice_date": str(normalized.get("invoice_date") or ""),
                    "mt103_ref": str(normalized.get("mt103_ref") or normalized.get("reference") or ""),
                    "beneficiary_account": str(normalized.get("beneficiary_account") or ""),
                }
                dedupe_key = _supplier_payment_dedupe_key(payment)
                if not all_orders and dedupe_key in seen_payment_keys:
                    continue
                seen_payment_keys.add(dedupe_key)
                payments.append(payment)
        return payments

    def _bank_fee_statement_preview_response(self, document: Mapping[str, Any], *, idempotent: bool) -> dict[str, Any]:
        payload = self._with_download_path(document)
        normalized = dict(payload.get("normalized_parse") or {})
        preview = dict(normalized.get("statement_import") or {})
        supplier_order_id = str(payload.get("supplier_order_id") or "")
        payload.update(
            {
                "preview_required": str(preview.get("import_status") or "") != "confirmed",
                "import_preview": preview,
                "idempotent": idempotent,
                "already_added": str(preview.get("import_status") or "") == "confirmed",
                "summary": self._with_canonical_exact_cost(
                    supplier_order_id,
                    build_financial_summary(
                        [payload],
                        list(payload.get("expense_lines") or []),
                        shipment=self.runtime.load_supplier_shipment(supplier_order_id) or {},
                    ),
                ),
            }
        )
        if str(document.get("preview_expires_at") or ""):
            payload.update(
                {
                    "durable_preview": True,
                    "durable_saved": True,
                    "active_saved": False,
                    "readback_confirmed": True,
                    "source_sha256": str(document.get("file_sha256") or ""),
                    "target_revision": str(preview.get("target_revision") or ""),
                    "expires_at": str(document.get("preview_expires_at") or ""),
                }
            )
        return payload

    def _with_cny_fee_equivalents(self, lines: list[Mapping[str, Any]], *, facts=None) -> list[dict[str, Any]]:
        cny_documents_by_natural_key = {
            str(document.get("natural_key") or ""): document
            for document in (facts["cny_documents"] if facts is not None else self.runtime.list_cny_documents())
            if str(document.get("natural_key") or "")
        }
        operations_by_document_id = {
            str(operation.get("source_document_id") or ""): operation
            for operation in (facts["cny_operations"] if facts is not None else self.runtime.list_cny_ledger_operations())
            if str(operation.get("source_document_id") or "")
        }
        enriched_lines: list[dict[str, Any]] = []
        for line in lines:
            payload = dict(line)
            raw = dict(payload.get("raw") or {})
            natural_key = str(raw.get("cny_ledger_natural_key") or "")
            if str(payload.get("currency") or "").upper() == "CNY" and natural_key:
                cny_document = cny_documents_by_natural_key.get(natural_key) or {}
                operation = operations_by_document_id.get(str(cny_document.get("document_id") or "")) or {}
                rub_value = abs(_parse_decimal(operation.get("rub_value_delta")) or Decimal("0"))
                if rub_value > 0 and str(operation.get("status") or "") != "blocked":
                    payload["amount_rub"] = _decimal_to_float(rub_value)
                    raw["rub_equivalent_status"] = "ok"
                    raw["cny_ledger_operation_id"] = str(operation.get("operation_id") or "")
                    raw["cny_ledger_rate"] = str(operation.get("effective_rate_before") or "")
                else:
                    raw["rub_equivalent_status"] = str(operation.get("error_reason") or operation.get("status") or "cny_ledger_pending")
                payload["raw"] = raw
            enriched_lines.append(payload)
        return enriched_lines

    def _ensure_supplier_order(self, supplier_order_id: str) -> None:
        if self.runtime.load_supplier_shipment(str(supplier_order_id or "").strip()) is None:
            raise ValueError(f"supplier shipment not found: {supplier_order_id}")

    def _shipment_registry_context(
        self,
        shipment_id: str,
        *,
        fallback_header: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized_shipment_id = str(shipment_id or "").strip()
        detail = self.runtime.load_supplier_shipment(normalized_shipment_id)
        if detail is None:
            if fallback_header is None:
                raise ValueError(f"supplier shipment not found: {shipment_id}")
            detail = {"header": fallback_header, "lines": []}
        from packages.application import supplier_payment_parts as parts
        attributed = parts.runtime_sources(self.runtime, normalized_shipment_id)
        attributed = parts.dto_sources(attributed) if attributed is not None else None
        saved = (attributed["financial_documents"] if attributed is not None else
                 self._refresh_saved_document_parses(self.runtime.list_supplier_financial_documents(normalized_shipment_id)))
        documents = [item for item in saved if item.get("parse_status") != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED]
        active_document_ids = {
            str(item.get("document_id") or "") for item in documents
        }
        expense_lines = [
            item
            for item in (attributed["financial_expense_lines"] if attributed is not None else
                         self.runtime.list_supplier_financial_expense_lines(normalized_shipment_id))
            if str(item.get("financial_document_id") or "")
            in active_document_ids
        ]
        summary = self._with_canonical_exact_cost(
            normalized_shipment_id,
            build_financial_summary(documents, expense_lines, shipment=detail),
        )
        try:
            from packages.application.warehouse_functional import load_supplier_flow_cost_state

            summary["functional_stage_costs"] = load_supplier_flow_cost_state(
                runtime=self.runtime,
                shipment_id=normalized_shipment_id,
            )
        except Exception as exc:
            blocker = f"Не удалось прочитать active functional version: {exc}"
            summary["functional_stage_costs"] = {
                stage: {
                    "status": "error",
                    "average_unit_cost_rub": None,
                    "certified": False,
                    "blocker": blocker,
                }
                for stage in ("production", "china_to_ff")
            }
        header = dict(detail.get("header") or fallback_header or {})
        if not header.get("shipment_id") and normalized_shipment_id:
            header["shipment_id"] = normalized_shipment_id
        return {
            "shipment_id": normalized_shipment_id,
            "header": header,
            "lines": [dict(item) for item in detail.get("lines") or []],
            "documents": documents,
            "expense_lines": expense_lines,
            "summary": summary,
        }

    def _with_canonical_exact_cost(
        self,
        shipment_id: str,
        summary: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Replace legacy aggregate exact fields with the warehouse-engine proof."""

        from packages.application.warehouse_functional import (
            load_supplier_line_cost_breakdown,
            supplier_cost_summary_fields,
        )

        result = dict(summary or {})
        breakdown = load_supplier_line_cost_breakdown(
            runtime=self.runtime,
            shipment_id=str(shipment_id or "").strip(),
        )
        per_unit = dict(result.get("per_unit") or {})
        per_unit.update(supplier_cost_summary_fields(breakdown))
        per_unit["supplier_cost_breakdown"] = breakdown
        result["per_unit"] = per_unit
        result["supplier_cost_breakdown"] = breakdown
        return result

    def _write_document_file(self, *, supplier_order_id: str, document_id: str, filename: str, body: bytes) -> str:
        safe_filename = _safe_filename(filename)
        target_dir = self.runtime.runtime_dir / "supplier_financial_documents" / "files" / supplier_order_id / document_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / safe_filename
        target_path.write_bytes(body)
        return _relative_to_runtime(self.runtime.runtime_dir, target_path)

    def _delete_owned_document_file(self, document: Mapping[str, Any]) -> dict[str, Any]:
        stored_file_path = str(document.get("stored_file_path") or "").strip()
        supplier_order_id = str(document.get("supplier_order_id") or "").strip()
        document_id = str(document.get("document_id") or "").strip()
        warnings: list[str] = []
        if not stored_file_path:
            return {"file_deleted": False, "warnings": warnings}
        try:
            target_path = self._resolve_runtime_file(stored_file_path)
        except ValueError as exc:
            return {"file_deleted": False, "warnings": [f"stored PDF was not removed: {exc}"]}
        files_root = (self.runtime.runtime_dir / "supplier_financial_documents" / "files").resolve()
        expected_dir = (files_root / supplier_order_id / document_id).resolve()
        if not _path_is_relative_to(expected_dir, files_root) or not _path_is_relative_to(target_path, expected_dir):
            return {"file_deleted": False, "warnings": ["stored PDF was not removed: path does not belong to this financial document"]}
        file_deleted = False
        try:
            if target_path.exists() and target_path.is_file():
                target_path.unlink()
                file_deleted = True
            elif target_path.exists():
                warnings.append("stored PDF was not removed: path is not a regular file")
            for directory in (expected_dir, expected_dir.parent):
                try:
                    directory.rmdir()
                except OSError:
                    pass
        except OSError as exc:
            warnings.append(f"stored PDF was not removed: {exc}")
        return {"file_deleted": file_deleted, "warnings": warnings}

    def _resolve_runtime_file(self, relative_path: str) -> Path:
        normalized = str(relative_path or "").strip()
        if not normalized:
            raise ValueError("runtime file path is empty")
        root = self.runtime.runtime_dir.resolve()
        path = (root / normalized).resolve()
        if root != path and root not in path.parents:
            raise ValueError("runtime file path escapes runtime dir")
        return path

    def _with_download_path(self, document: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(document)
        supplier_order_id = str(payload.get("bank_order_id") or payload.get("supplier_order_id") or "")
        document_id = str(payload.get("document_id") or "")
        payload["download_path"] = financial_document_download_path(supplier_order_id, document_id)
        return payload


def parse_financial_document_upload(
    file_bytes: bytes,
    *,
    filename: str = "financial-document.pdf",
    text_extractor: TextExtractor | None = None,
) -> dict[str, Any]:
    suffix = Path(filename).suffix.lower()
    if suffix in BINARY_FINANCIAL_DOCUMENT_EXTENSIONS:
        return parse_packing_list_workbook(file_bytes, filename=filename)
    return parse_financial_document_pdf(file_bytes, filename=filename, text_extractor=text_extractor)


def parse_financial_document_pdf(
    file_bytes: bytes,
    *,
    filename: str = "financial-document.pdf",
    text_extractor: TextExtractor | None = None,
) -> dict[str, Any]:
    extractor = text_extractor or extract_pdf_text_layer
    text, diagnostics, warnings = extractor(file_bytes, filename)
    parsed = parse_financial_document_text(
        text,
        filename=filename,
        extraction_diagnostics=diagnostics,
    )
    parsed["warnings"] = _dedupe_strings([*warnings, *_string_list(parsed.get("warnings"))])
    needs_pypdf_fallback = _customs_parse_missing_weight_or_value(parsed) or _bank_transfer_parse_missing_critical_fields(parsed)
    if (text_extractor is None or text_extractor is extract_pdf_text_layer) and needs_pypdf_fallback and dict(diagnostics).get("method") != "pypdf":
        pypdf_diagnostics: dict[str, Any] = {
            "filename": filename,
            "method": "pypdf",
            "fallback_from": dict(diagnostics).get("method") or "",
        }
        pypdf_text = _extract_pdf_text_with_pypdf(file_bytes, pypdf_diagnostics)
        if _is_text_layer_sufficient(pypdf_text):
            pypdf_diagnostics["text_char_count"] = len(pypdf_text)
            fallback = parse_financial_document_text(
                pypdf_text,
                filename=filename,
                extraction_diagnostics=pypdf_diagnostics,
            )
            if _pypdf_fallback_is_better(parsed, fallback):
                raw_parse = dict(fallback.get("raw_parse") or {})
                raw_parse["primary_extraction"] = dict(diagnostics)
                fallback["raw_parse"] = raw_parse
                fallback["warnings"] = _dedupe_strings(_string_list(fallback.get("warnings")))
                return _enrich_customs_goods_items_from_pdf_layout(fallback, file_bytes)
    return _enrich_customs_goods_items_from_pdf_layout(parsed, file_bytes)


def parse_packing_list_workbook(file_bytes: bytes, *, filename: str = "packing-list.xls") -> dict[str, Any]:
    raw_parse: dict[str, Any] = {
        "filename": filename,
        "extraction": {"method": "workbook", "extension": Path(filename).suffix.lower()},
    }
    warnings: list[str] = []
    errors: list[str] = []
    try:
        rows, sheet_name = _packing_list_workbook_rows(file_bytes, filename=filename)
    except Exception as exc:
        errors.append(f"packing list workbook parser failed: {exc}")
        payload = _parsed_payload(
            normalized={},
            expense_lines=[],
            raw_parse=raw_parse,
            warnings=warnings,
            errors=errors,
        )
        payload["parser_version"] = PACKING_LIST_PARSER_VERSION
        return payload
    raw_parse["sheet_name"] = sheet_name
    raw_parse["row_count"] = len(rows)
    normalized, parser_warnings = _parse_packing_list_rows(rows)
    warnings.extend(parser_warnings)
    payload = _parsed_payload(
        normalized=normalized,
        expense_lines=[],
        raw_parse=raw_parse,
        warnings=warnings,
        errors=errors,
    )
    payload["parser_version"] = PACKING_LIST_PARSER_VERSION
    return payload


def _packing_list_workbook_rows(file_bytes: bytes, *, filename: str) -> tuple[list[list[Any]], str]:
    if not file_bytes:
        raise ValueError("packing list workbook is empty")
    suffix = Path(filename).suffix.lower()
    if suffix == ".xlsx":
        try:
            from openpyxl import load_workbook  # type: ignore
        except Exception as exc:  # pragma: no cover - dependency availability is runtime-owned
            raise ValueError("openpyxl is not installed") from exc
        workbook = load_workbook(BytesIO(file_bytes), data_only=True, read_only=True)
        worksheet = next((sheet for sheet in workbook.worksheets if sheet.max_row), workbook.worksheets[0] if workbook.worksheets else None)
        if worksheet is None:
            raise ValueError("packing list workbook does not contain worksheets")
        return [[cell for cell in row] for row in worksheet.iter_rows(values_only=True)], worksheet.title
    if suffix == ".xls":
        try:
            import xlrd  # type: ignore
        except Exception as exc:  # pragma: no cover - dependency availability is runtime-owned
            raise ValueError("xlrd is not installed for .xls packing list parsing") from exc
        workbook = xlrd.open_workbook(file_contents=file_bytes)
        if workbook.nsheets <= 0:
            raise ValueError("packing list workbook does not contain worksheets")
        sheet = next((item for item in workbook.sheets() if item.nrows > 0), workbook.sheet_by_index(0))
        return [[sheet.cell_value(row_index, col_index) for col_index in range(sheet.ncols)] for row_index in range(sheet.nrows)], sheet.name
    raise ValueError("packing list upload must be an .xls or .xlsx file")


def _parse_packing_list_rows(rows: list[list[Any]]) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    title = _packing_list_title(rows)
    header_index, columns = _packing_list_header(rows)
    if header_index is None:
        return (
            {
                "document_type": FINANCIAL_DOCUMENT_TYPE_PACKING_LIST,
                "document_title": title,
                "document_number": _packing_list_document_number(title),
                "line_items": [],
            },
            ["Packing list parser did not find a supported table header"],
        )
    line_items: list[dict[str, Any]] = []
    totals: dict[str, Decimal | None] = {
        "total_cartons": None,
        "total_quantity": None,
        "total_gross_weight_kg": None,
        "total_volume_m3": None,
    }
    current_description = ""
    current_carton_size = ""
    for row_index, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        row_text = " ".join(_packing_cell_text(item) for item in row if _packing_cell_text(item))
        if not row_text:
            continue
        if _packing_is_total_row(row):
            totals["total_cartons"] = _packing_decimal(row, columns.get("carton_count")) or _packing_first_decimal(row)
            totals["total_quantity"] = _packing_decimal(row, columns.get("total_qty"))
            totals["total_gross_weight_kg"] = _packing_decimal(row, columns.get("total_gross_weight_kg"))
            totals["total_volume_m3"] = _packing_decimal(row, columns.get("volume_m3"))
            continue
        carton_range = _normalize_carton_range(_packing_cell(row, columns.get("carton_range")))
        carton_count = _packing_decimal(row, columns.get("carton_count"))
        total_qty = _packing_decimal(row, columns.get("total_qty"))
        gross_total = _packing_decimal(row, columns.get("total_gross_weight_kg"))
        if not carton_range and carton_count is None and total_qty is None and gross_total is None:
            continue
        description = _packing_cell_text(_packing_cell(row, columns.get("description")))
        if description:
            current_description = description
        carton_size = _packing_cell_text(_packing_cell(row, columns.get("carton_size")))
        if carton_size:
            current_carton_size = carton_size
        model = _packing_cell_text(_packing_cell(row, columns.get("model")))
        volume = _packing_decimal(row, columns.get("volume_m3"))
        if volume is not None and totals.get("total_volume_m3") is None and len(line_items) == 0:
            totals["total_volume_m3"] = volume
            volume = _packing_volume_from_size(current_carton_size, carton_count)
        elif volume is None:
            volume = _packing_volume_from_size(current_carton_size, carton_count)
        line_items.append(
            {
                "row_number": row_index,
                "carton_range": carton_range,
                "description": current_description,
                "model": model,
                "carton_count": _decimal_to_float(carton_count),
                "qty_per_carton": _decimal_to_float(_packing_decimal(row, columns.get("qty_per_carton"))),
                "total_qty": _decimal_to_float(total_qty),
                "gross_weight_per_carton_kg": _decimal_to_float(_packing_decimal(row, columns.get("gross_weight_per_carton_kg"))),
                "total_gross_weight_kg": _decimal_to_float(gross_total),
                "carton_size": current_carton_size,
                "volume_m3": _decimal_to_float_raw(volume),
            }
        )
    if totals["total_cartons"] is None:
        totals["total_cartons"] = _positive_decimal(_sum_decimal(item.get("carton_count") for item in line_items))
    if totals["total_quantity"] is None:
        totals["total_quantity"] = _positive_decimal(_sum_decimal(item.get("total_qty") for item in line_items))
    if totals["total_gross_weight_kg"] is None:
        totals["total_gross_weight_kg"] = _positive_decimal(_sum_decimal(item.get("total_gross_weight_kg") for item in line_items))
    if totals["total_volume_m3"] is None:
        totals["total_volume_m3"] = _positive_decimal(_sum_decimal(item.get("volume_m3") for item in line_items))
    model_count = len({str(item.get("model") or "").strip() for item in line_items if str(item.get("model") or "").strip()})
    carton_size = next((str(item.get("carton_size") or "") for item in line_items if str(item.get("carton_size") or "")), "")
    normalized = {
        "document_type": FINANCIAL_DOCUMENT_TYPE_PACKING_LIST,
        "document_title": title,
        "document_number": _packing_list_document_number(title),
        "total_cartons": _decimal_to_float(totals["total_cartons"]),
        "total_quantity": _decimal_to_float(totals["total_quantity"]),
        "total_gross_weight_kg": _decimal_to_float(totals["total_gross_weight_kg"]),
        "total_volume_m3": _decimal_to_float_raw(totals["total_volume_m3"]),
        "carton_size": carton_size,
        "model_count": model_count or None,
        "avg_qty_per_carton": _decimal_to_float(_safe_div(totals["total_quantity"], totals["total_cartons"])),
        "line_items": line_items,
        "line_item_count": len(line_items),
    }
    missing = [
        label
        for key, label in (
            ("total_cartons", "cartons"),
            ("total_quantity", "quantity"),
            ("total_gross_weight_kg", "gross weight"),
            ("total_volume_m3", "volume"),
        )
        if normalized.get(key) is None
    ]
    if missing:
        warnings.append("Packing list parser needs review: missing " + ", ".join(missing))
    return normalized, warnings


def _packing_list_title(rows: list[list[Any]]) -> str:
    for row in rows[:8]:
        text = " ".join(_packing_cell_text(item) for item in row if _packing_cell_text(item))
        if "装箱" in text or "packing" in text.casefold():
            return text
    return ""


def _packing_list_document_number(title: str) -> str:
    return _first_match(title, r"\b([A-Z0-9]{3,})\b", flags=re.I)


def _packing_list_header(rows: list[list[Any]]) -> tuple[int | None, dict[str, int]]:
    aliases = {
        "carton_range": ("箱号", "box", "carton"),
        "description": ("名称", "name", "specification", "规格"),
        "model": ("型号", "model"),
        "carton_count": ("外箱数量", "ctns", "carton qty", "cartons"),
        "qty_per_carton": ("数量/箱", "qty/ctn", "qty per carton"),
        "total_qty": ("总数量", "total qty", "quantity"),
        "gross_weight_per_carton_kg": ("毛重/箱", "g.w/ctn", "gross/ctn"),
        "total_gross_weight_kg": ("总毛重", "total gross", "gross weight"),
        "carton_size": ("纸箱尺寸", "carton size", "size"),
        "volume_m3": ("体积", "volume", "cbm"),
    }
    for index, row in enumerate(rows):
        normalized_cells = [_packing_header_text(item) for item in row]
        columns: dict[str, int] = {}
        for key, names in aliases.items():
            for col_index, value in enumerate(normalized_cells):
                if value and any(name.casefold() in value for name in names):
                    columns[key] = col_index
                    break
        if {"carton_range", "model", "carton_count", "total_qty"}.issubset(columns):
            return index, columns
    return None, {}


def _packing_is_total_row(row: list[Any]) -> bool:
    text = " ".join(_packing_cell_text(item) for item in row if _packing_cell_text(item)).casefold()
    return "total" in text or "合计" in text


def _packing_cell(row: list[Any], index: int | None) -> Any:
    if index is None or index < 0 or index >= len(row):
        return None
    return row[index]


def _packing_decimal(row: list[Any], index: int | None) -> Decimal | None:
    return _parse_decimal(_packing_cell(row, index))


def _packing_first_decimal(row: list[Any]) -> Decimal | None:
    for item in row:
        value = _parse_decimal(item)
        if value is not None:
            return value
    return None


def _packing_cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return _clean_value(str(value).replace("\n", " "))


def _packing_header_text(value: Any) -> str:
    return re.sub(r"\s+", " ", _packing_cell_text(value)).casefold()


def _normalize_carton_range(value: Any) -> str:
    text = _packing_cell_text(value)
    text = re.sub(r"\s+", "", text)
    text = text.replace("—", "-").replace("–", "-")
    text = re.sub(r"-{2,}", "-", text)
    return text


def _packing_volume_from_size(carton_size: str, carton_count: Decimal | None) -> Decimal | None:
    if carton_count is None or carton_count <= 0:
        return None
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*[*xх×]\s*(\d+(?:[.,]\d+)?)\s*[*xх×]\s*(\d+(?:[.,]\d+)?)", carton_size)
    if not match:
        return None
    dims = [_parse_decimal(item) for item in match.groups()]
    if any(item is None for item in dims):
        return None
    volume_per_carton = dims[0] * dims[1] * dims[2] / Decimal("1000000")  # type: ignore[operator]
    return volume_per_carton * carton_count


def _customs_parse_missing_weight_or_value(parsed: Mapping[str, Any]) -> bool:
    normalized = dict(parsed.get("normalized_parse") or {})
    if str(normalized.get("document_type") or "") != FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION:
        return False
    gross_weight = _positive_decimal(normalized.get("customs_gross_weight_kg") or normalized.get("gross_weight_kg"))
    customs_value = _positive_decimal(normalized.get("total_customs_value_rub"))
    return gross_weight is None or customs_value is None


def _bank_transfer_parse_missing_critical_fields(parsed: Mapping[str, Any]) -> bool:
    normalized = dict(parsed.get("normalized_parse") or {})
    if str(normalized.get("document_type") or "") != FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION:
        return False
    return bool(_bank_transfer_missing_critical_fields(normalized))


def _bank_transfer_missing_critical_fields(normalized: Mapping[str, Any]) -> list[str]:
    return [field for field in BANK_TRANSFER_CRITICAL_FIELDS if not normalized.get(field)]


def _pypdf_fallback_is_better(primary: Mapping[str, Any], fallback: Mapping[str, Any]) -> bool:
    primary_normalized = dict(primary.get("normalized_parse") or {})
    fallback_normalized = dict(fallback.get("normalized_parse") or {})
    primary_type = str(primary_normalized.get("document_type") or "")
    fallback_type = str(fallback_normalized.get("document_type") or "")
    if primary_type == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION and fallback_type == primary_type:
        return not _customs_parse_missing_weight_or_value(fallback)
    if primary_type == FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION and fallback_type == primary_type:
        return len(_bank_transfer_missing_critical_fields(fallback_normalized)) < len(_bank_transfer_missing_critical_fields(primary_normalized))
    return False


def parse_financial_document_text(
    text: str,
    *,
    filename: str = "",
    extraction_diagnostics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    normalized_text = _normalize_text(text)
    diagnostics = dict(extraction_diagnostics or {})
    raw_parse = {
        "filename": filename,
        "text_char_count": len(normalized_text),
        "text_line_count": len(_text_to_lines(normalized_text)),
        "extraction": diagnostics,
    }
    warnings: list[str] = []
    errors: list[str] = []
    if len(normalized_text.strip()) < 40:
        errors.append("financial document parser found no readable text layer")
        return _parsed_payload(
            normalized={},
            expense_lines=[],
            raw_parse=raw_parse,
            warnings=warnings,
            errors=errors,
        )
    classification = classify_financial_document(
        normalized_text, filename=filename
    )
    document_type = str(classification.get("document_type") or "")
    raw_parse["classification"] = classification
    if document_type == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE:
        normalized, expense_lines, parser_warnings = _parse_logistics_quote(normalized_text)
    elif document_type == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE:
        normalized, expense_lines, parser_warnings = _parse_logistics_invoice(normalized_text)
    elif document_type == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION:
        normalized, expense_lines, parser_warnings = _parse_customs_declaration(normalized_text)
    elif document_type == FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT:
        normalized, expense_lines, parser_warnings = _parse_bank_control_statement(text)
    elif document_type == FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION:
        if _looks_like_vtb_0401060(normalized_text):
            try:
                normalized, expense_lines, parser_warnings = _parse_vtb_0401060_transfer(normalized_text)
            except ValueError as exc:
                return _parsed_payload(normalized={}, expense_lines=[], raw_parse=raw_parse, warnings=[], errors=[str(exc)])
        else:
            normalized, expense_lines, parser_warnings = _parse_bank_transfer_application(normalized_text)
    elif document_type == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT:
        normalized, expense_lines, parser_warnings = _parse_vtb_bank_fee_statement(normalized_text)
    else:
        normalized, expense_lines, parser_warnings = {}, [], [
            "financial document type needs review"
        ]
    warnings.extend(parser_warnings)
    if document_type:
        normalized["document_type"] = document_type
    return _parsed_payload(
        normalized=normalized,
        expense_lines=expense_lines,
        raw_parse=raw_parse,
        warnings=warnings,
        errors=errors,
    )


def detect_financial_document_type(text: str, *, filename: str = "") -> str:
    return str(
        classify_financial_document(text, filename=filename).get("document_type")
        or ""
    )


def classify_financial_document(text: str, *, filename: str = "") -> dict[str, Any]:
    haystack = f"{filename}\n{text}".casefold()
    reasons: list[str] = []
    warnings: list[str] = []
    if _looks_like_bank_fee_statement(haystack):
        reasons.extend(
            [
                "document-wide bank statement header",
                "VTB bank identity",
                "account and statement-period structure",
            ]
        )
        if "счет на оплату" in haystack or "счёт на оплату" in haystack:
            warnings.append(
                "invoice wording appears inside statement operations and does not override bank structure"
            )
        return {
            "status": "classified",
            "document_type": FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
            "reasons": reasons,
            "warnings": warnings,
        }
    if "коммерческое предложение" in haystack and "transitplus" in haystack:
        return {"status": "classified", "document_type": FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE, "reasons": ["commercial proposal title and vendor identity"], "warnings": []}
    if (
        re.search(
            r"(?im)^\s*сч[её]т\s+на\s+оплату\s*№",
            haystack,
        )
        or (
            "счет_покупателю" in haystack
            and ("всего к оплате" in haystack or "итого:" in haystack)
        )
    ):
        return {"status": "classified", "document_type": FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE, "reasons": ["invoice title marker without conflicting bank-statement structure"], "warnings": []}
    if "декларация на товары" in haystack or re.search(r"\b\d{8}/\d{6}/\d{6,}\b", text):
        return {"status": "classified", "document_type": FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION, "reasons": ["customs declaration structure"], "warnings": []}
    if "ведомость банковского контроля по контракту" in haystack:
        return {"status": "classified", "document_type": FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT, "reasons": ["bank control statement title"], "warnings": []}
    if _looks_like_vtb_0401060(text):
        return {"status": "classified", "document_type": FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION, "reasons": ["original VTB 0401060 payment order"], "warnings": []}
    if "заявление" in haystack and "на перевод" in haystack:
        return {"status": "classified", "document_type": FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION, "reasons": ["transfer application structure"], "warnings": []}
    return {
        "status": "needs_review",
        "document_type": "",
        "reasons": ["no supported document structure reached the evidence threshold"],
        "warnings": ["manual document-type review is required"],
    }


def extract_pdf_text_layer(file_bytes: bytes, filename: str = "") -> tuple[str, dict[str, Any], list[str]]:
    warnings: list[str] = []
    diagnostics: dict[str, Any] = {"filename": filename}
    if shutil.which("pdftotext"):
        text = _extract_pdf_text_with_pdftotext(file_bytes)
        if _is_text_layer_sufficient(text):
            diagnostics["method"] = "pdftotext"
            diagnostics["text_char_count"] = len(text)
            return text, diagnostics, warnings
        diagnostics["pdftotext_text_nonempty"] = bool(text.strip())

    text = _extract_pdf_text_with_pypdf(file_bytes, diagnostics)
    if _is_text_layer_sufficient(text):
        diagnostics["method"] = "pypdf"
        diagnostics["text_char_count"] = len(text)
        return text, diagnostics, warnings
    if not diagnostics.get("pypdf_available"):
        warnings.append("pypdf text-layer parser is not installed")
    warnings.append("OCR fallback skipped: OCR tools are not configured for financial documents parser")
    diagnostics["method"] = diagnostics.get("method") or "no_readable_text_layer"
    diagnostics["text_char_count"] = len(text or "")
    return text or "", diagnostics, warnings


def build_financial_summary(
    documents: list[Mapping[str, Any]],
    expense_lines: list[Mapping[str, Any]],
    *,
    shipment: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    active_documents = [
        dict(document)
        for document in documents
        if str(document.get("parse_status") or "") != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
    ]
    active_lines = [
        dict(line)
        for line in expense_lines
        if any(str(document.get("document_id") or "") == str(line.get("financial_document_id") or "") for document in active_documents)
    ]
    cost_documents = [
        document
        for document in active_documents
        if str(document.get("parse_status") or "")
        in {FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED, FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED}
    ]
    cost_document_ids = {str(document.get("document_id") or "") for document in cost_documents}
    cost_lines = [
        line
        for line in active_lines
        if str(line.get("financial_document_id") or "") in cost_document_ids
        and str(line.get("status") or EXPENSE_LINE_STATUS_PARSED)
        in {EXPENSE_LINE_STATUS_PARSED, FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED}
    ]
    warnings: list[str] = []
    quote_docs = [doc for doc in active_documents if doc.get("document_type") == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE]
    invoice_docs = [doc for doc in cost_documents if doc.get("document_type") == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE]
    customs_docs = [doc for doc in cost_documents if doc.get("document_type") == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION]
    packing_docs = [doc for doc in active_documents if doc.get("document_type") == FINANCIAL_DOCUMENT_TYPE_PACKING_LIST]
    quote_doc = quote_docs[0] if quote_docs else {}
    quote_meta = dict(quote_doc.get("normalized_parse") or {})
    quote_required_complete = bool(quote_meta.get("quote_required_amounts_complete")) if quote_docs else False
    quote_missing_required = _string_list(quote_meta.get("quote_missing_required_amounts"))
    quote_lines = [line for line in active_lines if _line_document_type(line, active_documents) == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE]
    invoice_lines = [line for line in cost_lines if _line_document_type(line, cost_documents) == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE]
    customs_lines = [line for line in cost_lines if _line_document_type(line, cost_documents) == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION]

    quote_logistics_usd = _sum_decimal(
        line.get("amount")
        for line in quote_lines
        if line.get("currency") == "USD" and bool(line.get("included_in_logistics_efficiency"))
    )
    quote_customs_usd = _sum_decimal(
        line.get("amount")
        for line in quote_lines
        if line.get("currency") == "USD" and str(line.get("category") or "") == EXPENSE_CATEGORY_CUSTOMS_PAYMENTS
    )
    quote_total_usd = _parse_decimal(quote_doc.get("total_amount")) or _sum_decimal(
        line.get("amount") for line in quote_lines if line.get("currency") == "USD" and line.get("amount") is not None
    )
    quote_logistics_rub_cbr = _sum_decimal(line.get("amount_rub") for line in quote_lines if bool(line.get("included_in_logistics_efficiency")))
    invoice_fact_rub = _sum_decimal(line.get("amount_rub") for line in invoice_lines)
    invoice_vat_rub = _sum_decimal(line.get("vat_amount_rub") for line in invoice_lines)
    customs_fee_rub = _sum_decimal(line.get("amount_rub") for line in customs_lines if line.get("category") == EXPENSE_CATEGORY_CUSTOMS_FEE_1010)
    import_duty_rub = _sum_decimal(line.get("amount_rub") for line in customs_lines if line.get("category") == EXPENSE_CATEGORY_IMPORT_DUTY_2010)
    import_vat_rub = _sum_decimal(line.get("amount_rub") for line in customs_lines if line.get("category") == EXPENSE_CATEGORY_IMPORT_VAT_5010)
    customs_total_rub = _sum_decimal(line.get("amount_rub") for line in customs_lines if bool(line.get("included_in_customs_total")))
    customs_without_vat_rub = _sum_required(customs_fee_rub, import_duty_rub)
    delivery_customs_total_rub = _sum_required(invoice_fact_rub, customs_total_rub)
    factual_supply_expenses_rub = _factual_supply_expenses_rub(cost_documents, cost_lines)

    customs_metas = [dict(doc.get("normalized_parse") or {}) for doc in customs_docs]
    quote_gross_weight = _positive_decimal(quote_meta.get("gross_weight_kg"))
    customs_gross_weight = _positive_decimal(
        _sum_decimal(
            meta.get("customs_gross_weight_kg") if meta.get("customs_gross_weight_kg") is not None else meta.get("gross_weight_kg")
            for meta in customs_metas
        )
    )
    customs_net_weight = _positive_decimal(
        _sum_decimal(
            meta.get("customs_net_weight_kg") if meta.get("customs_net_weight_kg") is not None else meta.get("net_weight_kg")
            for meta in customs_metas
        )
    )
    quote_estimated_cargo_value_usd = _positive_decimal(quote_meta.get("estimated_cargo_value_usd"))
    customs_total_customs_value_rub = _positive_decimal(
        _sum_decimal(meta.get("total_customs_value_rub") for meta in customs_metas)
    )
    volume = _parse_decimal(quote_meta.get("volume_m3"))
    logistics_rub_per_kg = _safe_div(invoice_fact_rub, quote_gross_weight)
    logistics_rub_per_m3 = _safe_div(invoice_fact_rub, volume)
    if quote_docs and quote_gross_weight is None:
        warnings.append("Нет веса КП")
    if customs_docs and customs_gross_weight is None:
        warnings.append("Нет фактического веса из ДТ")
    if quote_docs and quote_estimated_cargo_value_usd is None:
        warnings.append("Нет стоимости груза по КП")
    if customs_docs and customs_total_customs_value_rub is None:
        warnings.append("Нет таможенной стоимости из ДТ")
    if quote_docs and volume is None:
        warnings.append("Объем из КП не распознан: ₽/м³ не рассчитан")

    per_kg_quote_weight = {
        "weight_kg": _decimal_to_float(quote_gross_weight),
        "logistics_invoice_rub_per_kg": _decimal_to_float(_safe_div(invoice_fact_rub, quote_gross_weight)),
        "customs_payments_rub_per_kg": _decimal_to_float(_safe_div(customs_total_rub, quote_gross_weight)),
        "delivery_customs_rub_per_kg": _decimal_to_float(_safe_div(delivery_customs_total_rub, quote_gross_weight)),
    }
    per_kg_customs_weight = {
        "weight_kg": _decimal_to_float(customs_gross_weight),
        "logistics_invoice_rub_per_kg": _decimal_to_float(_safe_div(invoice_fact_rub, customs_gross_weight)),
        "customs_payments_rub_per_kg": _decimal_to_float(_safe_div(customs_total_rub, customs_gross_weight)),
        "delivery_customs_rub_per_kg": _decimal_to_float(_safe_div(delivery_customs_total_rub, customs_gross_weight)),
    }
    quote_percent_of_cargo_value = {
        "cargo_value_usd": _decimal_to_float(quote_estimated_cargo_value_usd),
        "logistics_pct": _decimal_to_float(_percent(quote_logistics_usd, quote_estimated_cargo_value_usd)),
        "customs_pct": _decimal_to_float(_percent(quote_customs_usd, quote_estimated_cargo_value_usd)),
        "delivery_customs_pct": _decimal_to_float(_percent(quote_total_usd, quote_estimated_cargo_value_usd)),
    }
    fact_percent_of_customs_value = {
        "customs_value_rub": _decimal_to_float(customs_total_customs_value_rub),
        "customs_payments_without_vat_rub": _decimal_to_float(customs_without_vat_rub),
        "logistics_pct": _decimal_to_float(_percent(invoice_fact_rub, customs_total_customs_value_rub)),
        "customs_without_vat_pct": _decimal_to_float(_percent(customs_without_vat_rub, customs_total_customs_value_rub)),
        "customs_with_vat_pct": _decimal_to_float(_percent(customs_total_rub, customs_total_customs_value_rub)),
        "delivery_customs_pct": _decimal_to_float(_percent(delivery_customs_total_rub, customs_total_customs_value_rub)),
    }

    linked_quote_usd_for_rate = quote_logistics_usd if quote_required_complete else None
    rate_summary = _build_rate_summary(
        quote_doc=quote_doc,
        invoice_docs=invoice_docs,
        invoice_fact_rub=invoice_fact_rub,
        linked_quote_usd_component=linked_quote_usd_for_rate,
        quote_base_status="parsed" if quote_required_complete else ("missing_required_amounts" if quote_docs else ""),
    )
    total_units = _shipment_total_units(shipment)
    shipment_header = shipment.get("header") if isinstance(shipment, Mapping) and isinstance(shipment.get("header"), Mapping) else shipment
    shipment_header = shipment_header if isinstance(shipment_header, Mapping) else {}
    approx_yuan_rate = _positive_decimal(shipment_header.get("approx_yuan_rate"))
    invoice_amount_total = _positive_decimal(shipment_header.get("invoice_amount_total"))
    approx_invoice_cost_rub = (
        invoice_amount_total * approx_yuan_rate
        if invoice_amount_total is not None and approx_yuan_rate is not None
        else None
    )
    approx_landed_cost_per_unit_rub = _safe_div(
        approx_invoice_cost_rub + factual_supply_expenses_rub
        if approx_invoice_cost_rub is not None and factual_supply_expenses_rub is not None
        else None,
        total_units,
    )
    exact_cost = _build_exact_cost_summary(
        shipment_header=shipment_header,
        expense_lines=cost_lines,
        documents=cost_documents,
        factual_supply_expenses_rub=factual_supply_expenses_rub,
        total_units=total_units,
    )
    estimated_bank_rate = None
    if rate_summary.get("rate_sanity_status") == "ok":
        estimated_bank_rate = _estimate_bank_rate_on_quote_date(
            quote_doc=quote_doc,
            invoice_docs=invoice_docs,
            invoice_fact_rub=invoice_fact_rub,
            linked_quote_usd_component=linked_quote_usd_for_rate,
            quote_base_status="parsed" if quote_required_complete else ("missing_required_amounts" if quote_docs else ""),
        )
    quote_total_rate = estimated_bank_rate
    if quote_doc and not invoice_docs:
        quote_total_rate = _parse_decimal(quote_doc.get("cbr_usd_rate_value"))
    quote_total_rub_equivalent = quote_total_usd * quote_total_rate if quote_total_usd is not None and quote_total_rate is not None else None
    quote_delivery_customs_rub_per_unit = _safe_div(quote_total_rub_equivalent, total_units)
    fact_delivery_customs_rub_per_unit = _safe_div(delivery_customs_total_rub, total_units)
    if active_documents and total_units is None:
        warnings.append("Нет количества штук в поставке")
    warnings.extend(rate_summary.pop("warnings", []))
    if quote_docs and not quote_required_complete:
        missing_text = ", ".join(quote_missing_required) if quote_missing_required else "required quote amount(s)"
        warnings.append(f"КП требует проверки: не распознаны обязательные суммы ({missing_text}); расчётный курс не рассчитан")
    if quote_docs and invoice_docs and quote_logistics_usd is not None:
        warnings.append(
            "Auto-match candidate uses logistics quote lines excluding customs payments; exact line-level evidence is reviewable"
        )
    if quote_docs and not invoice_docs:
        warnings.append("Счета логиста не загружены: implied rate и факт логистики не рассчитаны")
    if invoice_docs and not quote_docs:
        warnings.append("КП логиста не загружено: quote vs invoice delta не рассчитан")

    return {
        "quote": {
            "total_usd": _decimal_to_float(quote_total_usd),
            "total_rub_equivalent": _decimal_to_float(quote_total_rub_equivalent),
            "logistics_usd": _decimal_to_float(quote_logistics_usd),
            "customs_payments_usd": _decimal_to_float(quote_customs_usd),
            "logistics_rub_cbr": _decimal_to_float(quote_logistics_rub_cbr),
            "gross_weight_kg": _decimal_to_float(quote_gross_weight),
            "estimated_cargo_value_usd": _decimal_to_float(quote_estimated_cargo_value_usd),
            "required_amounts_complete": quote_required_complete,
            "missing_required_amounts": quote_missing_required,
        },
        "invoices": {
            "fact_rub": _decimal_to_float(invoice_fact_rub),
            "vat_rub": _decimal_to_float(invoice_vat_rub),
            "document_count": len(invoice_docs),
        },
        "customs_declaration": {
            "customs_fee_1010_rub": _decimal_to_float(customs_fee_rub),
            "import_duty_2010_rub": _decimal_to_float(import_duty_rub),
            "import_vat_5010_rub": _decimal_to_float(import_vat_rub),
            "total_customs_payments_rub": _decimal_to_float(customs_total_rub),
            "customs_payments_without_vat_rub": _decimal_to_float(customs_without_vat_rub),
            "total_customs_value_rub": _decimal_to_float(customs_total_customs_value_rub),
            "gross_weight_kg": _decimal_to_float(customs_gross_weight),
            "net_weight_kg": _decimal_to_float(customs_net_weight),
            "document_count": len(customs_docs),
        },
        "packing_list": _packing_list_summary(packing_docs),
        "logistics_efficiency": {
            "rub_per_kg": _decimal_to_float(logistics_rub_per_kg),
            "rub_per_m3": _decimal_to_float(logistics_rub_per_m3),
            "gross_weight_kg": _decimal_to_float(quote_gross_weight),
            "volume_m3": _decimal_to_float(volume),
        },
        "per_kg": {
            "quote_weight": per_kg_quote_weight,
            "customs_weight": per_kg_customs_weight,
        },
        "per_unit": {
            "total_units": _decimal_to_float(total_units),
            "quote_delivery_customs_rub_per_unit": _decimal_to_float(quote_delivery_customs_rub_per_unit),
            "fact_delivery_customs_rub_per_unit": _decimal_to_float(fact_delivery_customs_rub_per_unit),
            "quote_total_rub_equivalent": _decimal_to_float(quote_total_rub_equivalent),
            "fact_delivery_customs_total_rub": _decimal_to_float(delivery_customs_total_rub),
            "factual_supply_expenses_rub": _decimal_to_float(factual_supply_expenses_rub),
            "approx_invoice_cost_rub": _decimal_to_float(approx_invoice_cost_rub),
            "approx_landed_cost_per_unit_rub": _decimal_to_float(approx_landed_cost_per_unit_rub),
            **exact_cost,
        },
        "percent_of_value": {
            "quote_cargo_value": quote_percent_of_cargo_value,
            "fact_customs_value": fact_percent_of_customs_value,
        },
        "quote_invoice_match": rate_summary,
        "warnings": _dedupe_strings(warnings),
    }


def _packing_list_summary(documents: list[Mapping[str, Any]]) -> dict[str, Any]:
    if not documents:
        return {
            "document_count": 0,
            "total_cartons": None,
            "total_quantity": None,
            "total_gross_weight_kg": None,
            "total_volume_m3": None,
            "carton_size": "",
            "model_count": None,
            "avg_qty_per_carton": None,
        }
    metas = [dict(document.get("normalized_parse") or {}) for document in documents]
    primary = metas[0] if metas else {}
    total_cartons = _positive_decimal(_sum_decimal(meta.get("total_cartons") for meta in metas))
    total_quantity = _positive_decimal(_sum_decimal(meta.get("total_quantity") for meta in metas))
    total_gross = _positive_decimal(_sum_decimal(meta.get("total_gross_weight_kg") for meta in metas))
    total_volume = _positive_decimal(_sum_decimal(meta.get("total_volume_m3") for meta in metas))
    return {
        "document_count": len(documents),
        "document_number": str(primary.get("document_number") or primary.get("document_title") or ""),
        "total_cartons": _decimal_to_float(total_cartons),
        "total_quantity": _decimal_to_float(total_quantity),
        "total_gross_weight_kg": _decimal_to_float(total_gross),
        "total_volume_m3": _decimal_to_float_raw(total_volume),
        "carton_size": str(primary.get("carton_size") or ""),
        "model_count": primary.get("model_count"),
        "avg_qty_per_carton": _decimal_to_float(_safe_div(total_quantity, total_cartons)),
    }


def _shipment_total_units(shipment: Mapping[str, Any] | None) -> Decimal | None:
    if not isinstance(shipment, Mapping):
        return None
    header = shipment.get("header") if isinstance(shipment.get("header"), Mapping) else shipment
    total = _positive_decimal(dict(header).get("product_qty_total"))
    if total is not None:
        return total
    lines = shipment.get("lines") if isinstance(shipment.get("lines"), list) else []
    return _positive_decimal(
        _sum_decimal(
            item.get("qty")
            for item in lines
            if isinstance(item, Mapping) and str(item.get("line_type") or "") == "product"
        )
    )


def build_supplier_shipment_registry(contexts: list[Mapping[str, Any]]) -> dict[str, Any]:
    sorted_contexts = sorted(
        [dict(item) for item in contexts],
        key=lambda item: _registry_sort_key(item),
    )
    columns = [_registry_column(item) for item in sorted_contexts]
    warnings = _registry_date_warnings(sorted_contexts)
    sections = []
    for section_id, title, rows in _registry_row_definitions():
        section_rows = []
        for row_id, label, cell_factory in rows:
            section_rows.append(
                {
                    "row_id": row_id,
                    "label": label,
                    "cells": {
                        column["shipment_id"]: cell_factory(context)
                        for column, context in zip(columns, sorted_contexts, strict=False)
                    },
                }
            )
        sections.append({"section_id": section_id, "title": title, "rows": section_rows})
    return {
        "contract_name": "sheet_vitrina_v1_supplier_shipment_registry",
        "status": "ok",
        "columns": columns,
        "sections": sections,
        "warnings": warnings,
        "meta": {
            "shipment_count": len(columns),
            "warning_count": len(warnings),
            "sort": "invoice_date/shipment_date/created_at ascending; newer shipments are rightmost",
        },
    }


def build_supplier_shipment_registry_quote_comparison(
    *,
    quote_context: Mapping[str, Any],
    shipment_context: Mapping[str, Any],
    uploaded_filename: str,
) -> dict[str, Any]:
    quote_doc = _registry_doc(quote_context, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE)
    parse_status = str(quote_doc.get("parse_status") or "")
    sections = _comparison_sections(quote_context, shipment_context)
    warnings = _dedupe_strings(
        [
            *_string_list(quote_doc.get("warnings")),
            *_string_list(quote_doc.get("errors")),
            *_comparison_quote_unit_estimator_warnings(quote_context, shipment_context),
        ]
    )
    return {
        "contract_name": "sheet_vitrina_v1_supplier_shipment_registry_quote_comparison",
        "status": "needs_review" if parse_status == FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW else "ok",
        "quote": _comparison_quote_payload(quote_context, uploaded_filename=uploaded_filename),
        "selected_shipment": _comparison_shipment_payload(shipment_context),
        "sections": sections,
        "warnings": warnings,
    }


def _comparison_quote_payload(context: Mapping[str, Any], *, uploaded_filename: str) -> dict[str, Any]:
    quote_doc = _registry_doc(context, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE)
    normalized = dict(quote_doc.get("normalized_parse") or {})
    return {
        "filename": uploaded_filename,
        "parse_status": quote_doc.get("parse_status") or "",
        "document_type": quote_doc.get("document_type") or "",
        "vendor": quote_doc.get("vendor") or normalized.get("vendor") or "",
        "quote_date": normalized.get("quote_date") or quote_doc.get("document_date") or "",
        "tariff": normalized.get("tariff") or "",
        "route": normalized.get("route") or _registry_route(context),
        "normalized_parse": normalized,
        "summary": _registry_summary(context),
        "warnings": _dedupe_strings(_string_list(quote_doc.get("warnings"))),
        "errors": _dedupe_strings(_string_list(quote_doc.get("errors"))),
    }


def _comparison_shipment_payload(context: Mapping[str, Any]) -> dict[str, Any]:
    column = _registry_column(context)
    return {
        **column,
        "supplier": _registry_header(context).get("supplier_name") or "",
        "logistics_vendor": _registry_logistics_vendor(context),
        "document_status": _registry_document_status(context),
        "summary": _registry_summary(context),
    }


def _comparison_sections(
    quote_context: Mapping[str, Any],
    shipment_context: Mapping[str, Any],
) -> list[dict[str, Any]]:
    sections = [
        (
            "cargo_physics",
            "A. Физика груза",
            [
                _comparison_row(
                    "gross_weight_kg",
                    "Вес, кг",
                    _registry_number(_summary_path(quote_context, "quote", "gross_weight_kg"), suffix=" кг"),
                    _registry_number(_summary_path(shipment_context, "customs_declaration", "gross_weight_kg"), suffix=" кг"),
                    suffix=" кг",
                ),
                _comparison_row(
                    "volume_m3",
                    "Объём, м³",
                    _registry_number(_summary_path(quote_context, "logistics_efficiency", "volume_m3"), suffix=" м³"),
                    _registry_number(_summary_path(shipment_context, "logistics_efficiency", "volume_m3"), suffix=" м³"),
                    suffix=" м³",
                ),
                _comparison_row(
                    "cargo_value_usd",
                    "Стоимость груза, USD",
                    _quote_cargo_usd_cell(quote_context),
                    _quote_cargo_usd_cell(shipment_context),
                    suffix=" USD",
                ),
            ],
        ),
        (
            "quote_logistics",
            "B. КП / логистика",
            [
                _comparison_row(
                    "quote_logistics_usd",
                    "Услуги логиста, USD",
                    _quote_money_cell(quote_context, _summary_path(quote_context, "quote", "logistics_usd"), "USD", "logistics_usd"),
                    _quote_money_cell(shipment_context, _summary_path(shipment_context, "quote", "logistics_usd"), "USD", "logistics_usd"),
                    suffix=" USD",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "quote_customs_usd",
                    "Таможня по КП/оценке, USD",
                    _quote_money_cell(quote_context, _summary_path(quote_context, "quote", "customs_payments_usd"), "USD", "customs_payments_usd"),
                    _quote_money_cell(shipment_context, _summary_path(shipment_context, "quote", "customs_payments_usd"), "USD", "customs_payments_usd"),
                    suffix=" USD",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "quote_total_usd",
                    "Всего доставка+таможня, USD",
                    _quote_money_cell(quote_context, _summary_path(quote_context, "quote", "total_usd"), "USD", "total_usd"),
                    _quote_money_cell(shipment_context, _summary_path(shipment_context, "quote", "total_usd"), "USD", "total_usd"),
                    suffix=" USD",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "quote_logistics_pct",
                    "КП: услуги логиста, % от стоимости груза",
                    _quote_percent_of_cargo_value_cell(quote_context, "logistics_pct"),
                    _quote_percent_of_cargo_value_cell(shipment_context, "logistics_pct"),
                    suffix="%",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "quote_customs_pct",
                    "КП: таможня, % от стоимости груза",
                    _quote_percent_of_cargo_value_cell(quote_context, "customs_pct"),
                    _quote_percent_of_cargo_value_cell(shipment_context, "customs_pct"),
                    suffix="%",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "quote_total_pct",
                    "КП: доставка+таможня, % от стоимости груза",
                    _quote_percent_of_cargo_value_cell(quote_context, "delivery_customs_pct"),
                    _quote_percent_of_cargo_value_cell(shipment_context, "delivery_customs_pct"),
                    suffix="%",
                    direction="lower_is_better",
                ),
            ],
        ),
        (
            "normalized",
            "C. Нормализованные метрики",
            [
                _comparison_row(
                    "logistics_rub_per_kg",
                    "Услуги логиста, ₽/кг",
                    _registry_money(_quote_component_rub_per_kg_for_comparison(quote_context, "logistics"), "₽"),
                    _registry_money(_summary_path(shipment_context, "per_kg", "customs_weight", "logistics_invoice_rub_per_kg"), "₽"),
                    suffix=" ₽",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "customs_rub_per_kg",
                    "Таможня, ₽/кг",
                    _registry_money(_quote_component_rub_per_kg_for_comparison(quote_context, "customs"), "₽"),
                    _registry_money(_summary_path(shipment_context, "per_kg", "customs_weight", "customs_payments_rub_per_kg"), "₽"),
                    suffix=" ₽",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "delivery_customs_rub_per_kg",
                    "Доставка+таможня, ₽/кг",
                    _registry_money(_quote_component_rub_per_kg_for_comparison(quote_context, "total"), "₽"),
                    _registry_money(_summary_path(shipment_context, "per_kg", "customs_weight", "delivery_customs_rub_per_kg"), "₽"),
                    suffix=" ₽",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "delivery_customs_rub_per_unit",
                    "Доставка+таможня, ₽/шт",
                    _quote_delivery_customs_rub_per_unit_estimate_cell(quote_context, shipment_context),
                    _registry_money(_summary_path(shipment_context, "per_unit", "fact_delivery_customs_rub_per_unit"), "₽"),
                    suffix=" ₽",
                    direction="lower_is_better",
                ),
                _comparison_row(
                    "delivery_customs_pct_of_value",
                    "Доставка+таможня, % от стоимости",
                    _quote_percent_of_cargo_value_cell(quote_context, "delivery_customs_pct"),
                    _registry_percent(_summary_path(shipment_context, "percent_of_value", "fact_customs_value", "delivery_customs_pct")),
                    suffix="%",
                    direction="lower_is_better",
                ),
            ],
        ),
        (
            "lead_times",
            "D. Сроки",
            [
                _comparison_row(
                    "quote_delivery_days",
                    "Срок доставки по КП",
                    _quote_delivery_days_cell(quote_context),
                    _quote_delivery_days_cell(shipment_context),
                    suffix=" дн.",
                    decimals=0,
                ),
                _comparison_row(
                    "days_to_customs_declaration",
                    "Срок до ДТ",
                    _registry_blank(),
                    _registry_number(_days_to_customs_declaration(shipment_context), suffix=" дн.", decimals=0),
                    suffix=" дн.",
                    decimals=0,
                ),
            ],
        ),
    ]
    return [{"section_id": section_id, "title": title, "rows": rows} for section_id, title, rows in sections]


def _comparison_row(
    row_id: str,
    label: str,
    quote_cell: Mapping[str, Any],
    shipment_cell: Mapping[str, Any],
    *,
    suffix: str = "",
    decimals: int = 2,
    direction: str = "neutral",
) -> dict[str, Any]:
    quote_payload = dict(quote_cell or _registry_blank())
    shipment_payload = dict(shipment_cell or _registry_blank())
    return {
        "row_id": row_id,
        "label": label,
        "quote": quote_payload,
        "shipment": shipment_payload,
        "difference": _comparison_difference_cell(
            quote_payload,
            shipment_payload,
            suffix=suffix,
            decimals=decimals,
        ),
        "status": _comparison_status_cell(quote_payload, shipment_payload, direction=direction),
    }


def _comparison_difference_cell(
    quote_cell: Mapping[str, Any],
    shipment_cell: Mapping[str, Any],
    *,
    suffix: str,
    decimals: int,
) -> dict[str, Any]:
    quote_value = _parse_decimal(quote_cell.get("value") if isinstance(quote_cell, Mapping) else None)
    shipment_value = _parse_decimal(shipment_cell.get("value") if isinstance(shipment_cell, Mapping) else None)
    if quote_value is None or shipment_value is None:
        return _registry_blank()
    delta = quote_value - shipment_value
    delta_cell = _registry_number(delta, suffix=suffix, decimals=decimals, signed=True)
    pct_delta = _percent(delta, shipment_value)
    if pct_delta is not None:
        pct_cell = _registry_number(pct_delta, suffix="%", decimals=2, signed=True)
        delta_cell["display"] = f"{delta_cell['display']} · {pct_cell['display']}"
    return delta_cell


def _comparison_status_cell(
    quote_cell: Mapping[str, Any],
    shipment_cell: Mapping[str, Any],
    *,
    direction: str,
) -> dict[str, Any]:
    if direction != "lower_is_better":
        return _registry_blank()
    quote_value = _parse_decimal(quote_cell.get("value") if isinstance(quote_cell, Mapping) else None)
    shipment_value = _parse_decimal(shipment_cell.get("value") if isinstance(shipment_cell, Mapping) else None)
    if quote_value is None or shipment_value is None:
        return _registry_blank()
    delta = quote_value - shipment_value
    tolerance = max(abs(shipment_value) * Decimal("0.005"), Decimal("0.01"))
    if abs(delta) <= tolerance:
        return _registry_cell("equal", "примерно равно")
    if delta < 0:
        return _registry_cell("better", "КП выгоднее")
    return _registry_cell("worse", "КП дороже")


def _comparison_quote_unit_estimator_warnings(
    quote_context: Mapping[str, Any],
    shipment_context: Mapping[str, Any],
) -> list[str]:
    quote_total_rub = _parse_decimal(_summary_path(quote_context, "quote", "total_rub_equivalent"))
    quote_weight = _parse_decimal(_summary_path(quote_context, "quote", "gross_weight_kg"))
    if quote_total_rub is None or quote_weight is None or quote_weight == 0:
        return []
    if _selected_shipment_units_per_kg_estimator(shipment_context) is None:
        return [QUOTE_UNIT_ESTIMATOR_MISSING_WARNING]
    return []


def _quote_delivery_customs_rub_per_unit_estimate_cell(
    quote_context: Mapping[str, Any],
    shipment_context: Mapping[str, Any],
) -> dict[str, Any]:
    quote_total_rub = _parse_decimal(_summary_path(quote_context, "quote", "total_rub_equivalent"))
    quote_weight = _parse_decimal(_summary_path(quote_context, "quote", "gross_weight_kg"))
    estimator = _selected_shipment_units_per_kg_estimator(shipment_context)
    if quote_total_rub is None or quote_weight is None or quote_weight == 0 or estimator is None:
        cell = _registry_blank()
        if quote_total_rub is not None and quote_weight is not None and quote_weight != 0:
            cell["note"] = QUOTE_UNIT_ESTIMATOR_MISSING_WARNING
        return cell
    units_per_kg = estimator["units_per_kg"]
    estimated_quote_units = quote_weight * units_per_kg
    value = _safe_div(quote_total_rub, estimated_quote_units)
    if value is None:
        cell = _registry_blank()
        cell["note"] = QUOTE_UNIT_ESTIMATOR_MISSING_WARNING
        return cell
    cell = _registry_money(value, "₽")
    units_per_kg_display = _registry_number(units_per_kg).get("display") or "—"
    estimated_units_display = _registry_number(estimated_quote_units, decimals=0).get("display") or "—"
    cell["note"] = f"оценочно по {units_per_kg_display} шт/кг из выбранной поставки; {estimated_units_display} шт."
    cell["estimator"] = {
        "method": "selected_shipment_units_per_kg",
        "units_per_kg": _decimal_to_float(units_per_kg),
        "estimated_quote_units": _decimal_to_float(estimated_quote_units),
        "quote_gross_weight_kg": _decimal_to_float(quote_weight),
        "selected_shipment_total_units": _decimal_to_float(estimator["total_units"]),
        "selected_shipment_weight_base_kg": _decimal_to_float(estimator["weight_base_kg"]),
        "selected_shipment_weight_source": estimator["weight_source"],
    }
    return cell


def _selected_shipment_units_per_kg_estimator(context: Mapping[str, Any]) -> dict[str, Any] | None:
    total_units = _parse_decimal(_summary_path(context, "per_unit", "total_units"))
    if total_units is None or total_units <= 0:
        return None
    weight_source = "customs_gross_weight_kg"
    weight_base = _parse_decimal(_summary_path(context, "customs_declaration", "gross_weight_kg"))
    if weight_base is None or weight_base <= 0:
        weight_source = "quote_gross_weight_kg"
        weight_base = _parse_decimal(_summary_path(context, "quote", "gross_weight_kg"))
    if weight_base is None or weight_base <= 0:
        return None
    units_per_kg = _safe_div(total_units, weight_base)
    if units_per_kg is None or units_per_kg <= 0:
        return None
    return {
        "total_units": total_units,
        "weight_base_kg": weight_base,
        "weight_source": weight_source,
        "units_per_kg": units_per_kg,
    }


def _quote_component_rub_per_kg_for_comparison(context: Mapping[str, Any], component: str) -> Decimal | None:
    rate = _parse_decimal(_summary_path(context, "quote_invoice_match", "estimated_bank_rate_on_quote_date"))
    quote_doc = _registry_doc(context, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE)
    if rate is None:
        rate = _parse_decimal(quote_doc.get("cbr_usd_rate_value"))
    if rate is None:
        rate = _parse_decimal(dict(_registry_quote_meta(context).get("cbr_usd_rate") or {}).get("rate_value"))
    weight = _parse_decimal(_summary_path(context, "quote", "gross_weight_kg"))
    if component == "logistics":
        usd = _parse_decimal(_summary_path(context, "quote", "logistics_usd"))
    elif component == "customs":
        usd = _parse_decimal(_summary_path(context, "quote", "customs_payments_usd"))
    else:
        usd = _parse_decimal(_summary_path(context, "quote", "total_usd"))
    return _safe_div(usd * rate if usd is not None and rate is not None else None, weight)


def _quote_delivery_days_cell(context: Mapping[str, Any]) -> dict[str, Any]:
    quote = _registry_quote_meta(context)
    min_days = _int_or_none(quote.get("delivery_days_min"))
    max_days = _int_or_none(quote.get("delivery_days_max"))
    value = max_days or min_days
    display = _quote_delivery_days_display(context)
    if value is None:
        return _quote_field_unavailable_cell(context, "delivery_days")
    return _registry_cell(_decimal_to_float(Decimal(str(value))), display or "—")


def _quote_percent_of_cargo_value_cell(context: Mapping[str, Any], field_key: str) -> dict[str, Any]:
    value = _summary_path(context, "percent_of_value", "quote_cargo_value", field_key)
    cell = _registry_percent(value)
    if cell.get("value") is not None:
        return cell
    if not _quote_document_present(context):
        return _quote_document_missing_cell()
    if _positive_decimal(_summary_path(context, "quote", "estimated_cargo_value_usd")) is None:
        source_status = _quote_field_source_status(context, "estimated_cargo_value_usd")
        return _registry_status_cell(
            "нет стоимости груза в КП",
            status="warning" if source_status == QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR else "",
            quality="quote_cargo_value_missing",
            source_status=source_status or "quote_cargo_value_missing",
            reason="quote_cargo_value_missing",
            note="Процент не рассчитан, потому что в КП нет/не распознана стоимость груза",
        )
    return _quote_field_unavailable_cell(context, field_key)


def _registry_row_definitions() -> list[tuple[str, str, list[tuple[str, str, Callable[[Mapping[str, Any]], dict[str, Any]]]]]]:
    return [
        (
            "passport",
            "A. Паспорт поставки",
            [
                ("shipment_id", "order id / supplier order id", lambda item: _registry_text(_registry_header(item).get("shipment_id"))),
                ("invoice_no", "номер заказа / инвойса", lambda item: _registry_text(_registry_header(item).get("invoice_no"))),
                ("contract_no", "номер контракта", lambda item: _registry_text(_registry_header(item).get("contract_no"))),
                ("supplier", "поставщик", lambda item: _registry_text(_registry_header(item).get("supplier_name"))),
                ("logistics_vendor", "логист", lambda item: _registry_text(_registry_logistics_vendor(item))),
                ("route", "маршрут", lambda item: _registry_text(_registry_route(item))),
                ("document_status", "статус документов / warnings", lambda item: _registry_text(_registry_document_status(item))),
            ],
        ),
        (
            "quote_logistics",
            "B. КП логиста",
            [
                ("quote_total_usd", "КП всего USD", lambda item: _quote_money_cell(item, _summary_path(item, "quote", "total_usd"), "USD", "total_usd")),
                ("quote_total_rub", "КП всего ₽", lambda item: _quote_rub_cell(item, _summary_path(item, "quote", "total_rub_equivalent"), "₽")),
                ("quote_logistics_usd", "КП логистика USD", lambda item: _quote_money_cell(item, _summary_path(item, "quote", "logistics_usd"), "USD", "logistics_usd")),
                ("quote_customs_usd", "КП таможня USD", lambda item: _quote_money_cell(item, _summary_path(item, "quote", "customs_payments_usd"), "USD", "customs_payments_usd")),
                ("quote_cargo_usd", "стоимость груза USD по КП", lambda item: _quote_cargo_usd_cell(item)),
                ("quote_cargo_cny", "стоимость груза CNY по КП", lambda item: _quote_cargo_cny_cell(item)),
                ("quote_weight", "вес по КП", lambda item: _quote_number_cell(item, _summary_path(item, "quote", "gross_weight_kg"), "gross_weight_kg", suffix=" кг")),
                ("quote_volume", "объём по КП", lambda item: _quote_number_cell(item, _summary_path(item, "logistics_efficiency", "volume_m3"), "volume_m3", suffix=" м³")),
                ("quote_delivery_days", "срок доставки по КП / обещанный срок логиста", lambda item: _quote_delivery_days_cell(item)),
            ],
        ),
        (
            "quote_normalized",
            "C. Нормализованные метрики по КП",
            [
                ("quote_logistics_pct", "КП: услуги логиста, % от стоимости груза по КП", lambda item: _quote_percent_of_cargo_value_cell(item, "logistics_pct")),
                ("quote_customs_pct", "КП: таможня, % от стоимости груза по КП", lambda item: _quote_percent_of_cargo_value_cell(item, "customs_pct")),
                ("quote_total_pct", "КП: доставка+таможня, % от стоимости груза по КП", lambda item: _quote_percent_of_cargo_value_cell(item, "delivery_customs_pct")),
                ("quote_logistics_usd_per_quote_kg", "КП: услуги логиста, USD/кг по весу КП", lambda item: _quote_money_cell(item, _quote_component_per_quote_kg_usd(item, "logistics"), "USD", "logistics_usd_per_quote_kg")),
                ("quote_customs_usd_per_quote_kg", "КП: таможня, USD/кг по весу КП", lambda item: _quote_money_cell(item, _quote_component_per_quote_kg_usd(item, "customs"), "USD", "customs_usd_per_quote_kg")),
                ("quote_total_usd_per_quote_kg", "КП: доставка+таможня, USD/кг по весу КП", lambda item: _quote_money_cell(item, _quote_component_per_quote_kg_usd(item, "total"), "USD", "total_usd_per_quote_kg")),
                ("quote_total_rub_per_unit", "КП: доставка+таможня, ₽/шт по количеству поставки", lambda item: _quote_rub_cell(item, _summary_path(item, "per_unit", "quote_delivery_customs_rub_per_unit"), "₽", waiting_status=True, waiting_allowed=_quote_total_per_unit_waiting_available(item))),
                ("quote_logistics_rub_per_quote_kg", "КП: услуги логиста, ₽/кг по весу КП", lambda item: _quote_rub_cell(item, _quote_component_per_kg(item, "logistics"), "₽", waiting_status=True, waiting_allowed=_quote_component_per_quote_kg_waiting_available(item, "logistics"))),
                ("quote_customs_rub_per_quote_kg", "КП: таможня, ₽/кг по весу КП", lambda item: _quote_rub_cell(item, _quote_component_per_kg(item, "customs"), "₽", waiting_status=True, waiting_allowed=_quote_component_per_quote_kg_waiting_available(item, "customs"))),
                ("quote_total_rub_per_quote_kg", "КП: доставка+таможня, ₽/кг по весу КП", lambda item: _quote_rub_cell(item, _quote_component_per_kg(item, "total"), "₽", waiting_status=True, waiting_allowed=_quote_component_per_quote_kg_waiting_available(item, "total"))),
                ("fact_logistics_per_quote_kg", "факт: услуги логиста ₽/кг по весу КП", lambda item: _logistics_expense_quality_cell(item, _registry_money(_summary_path(item, "per_kg", "quote_weight", "logistics_invoice_rub_per_kg"), "₽"))),
                ("fact_customs_per_quote_kg", "факт: таможня ₽/кг по весу КП", lambda item: _registry_money(_summary_path(item, "per_kg", "quote_weight", "customs_payments_rub_per_kg"), "₽")),
                ("fact_total_per_quote_kg", "факт: доставка+таможня ₽/кг по весу КП", lambda item: _logistics_expense_quality_cell(item, _registry_money(_summary_path(item, "per_kg", "quote_weight", "delivery_customs_rub_per_kg"), "₽"))),
            ],
        ),
        (
            "lead_times",
            "D. Сроки",
            [
                ("order_date", "дата заказа", lambda item: _registry_date(_date_part(_registry_header(item).get("created_at")))),
                ("invoice_date", "дата invoice", lambda item: _registry_date(_registry_header(item).get("invoice_date"))),
                ("shipment_date", "Плановая дата отгрузки", lambda item: _registry_strict_date(_registry_header(item).get("shipment_date"))),
                ("actual_shipment_date", "Фактическая дата отгрузки", lambda item: _registry_strict_date(_registry_header(item).get("actual_shipment_date"))),
                ("actual_ff_acceptance_date", "Фактическая дата приёмки на ФФ", lambda item: _registry_strict_date(_registry_header(item).get("actual_ff_acceptance_date"))),
                ("quote_delivery_days", "срок доставки по КП / обещанный срок логиста", lambda item: _quote_delivery_days_cell(item)),
                ("planned_production_days", "Плановый срок производства", lambda item: _production_duration_cell(item, "planned")),
                ("actual_production_days", "Фактический срок производства", lambda item: _production_duration_cell(item, "actual")),
                ("actual_delivery_days", "Фактический срок доставки", lambda item: _registry_number(_actual_delivery_days(item), suffix=" дн.", decimals=0)),
                ("days_to_customs_declaration", "Срок до ДТ / таможни", lambda item: _days_to_customs_declaration_cell(item)),
            ],
        ),
        (
            "cargo_physics",
            "E. Физика груза",
            [
                ("packing_list_units", "количество штук по packing list", lambda item: _registry_number(_summary_path(item, "packing_list", "total_quantity"), decimals=0)),
                ("packing_list_weight", "вес по packing list", lambda item: _registry_number(_summary_path(item, "packing_list", "total_gross_weight_kg"), suffix=" кг")),
                ("packing_list_volume", "объём по packing list", lambda item: _registry_number(_summary_path(item, "packing_list", "total_volume_m3"), suffix=" м³")),
                ("packing_list_density", "плотность кг/м³ по packing list", lambda item: _registry_number(_packing_list_density(item), suffix=" кг/м³")),
                ("packing_list_units_per_kg", "штук/кг по packing list", lambda item: _registry_number(_packing_list_units_per_kg(item))),
                ("customs_weight", "вес по ДТ", lambda item: _registry_number(_summary_path(item, "customs_declaration", "gross_weight_kg"), suffix=" кг")),
                ("units_per_customs_kg", "штук/кг по ДТ", lambda item: _registry_number(_customs_units_per_kg_from_packing_list(item))),
            ],
        ),
        (
            "cargo_value",
            "F. Стоимость товара",
            [
                ("invoice_amount", "инвойсная стоимость", lambda item: _invoice_amount_cell(item)),
                ("factory_paid_rub", "оплачено фабрике, ₽", lambda item: _registry_money(_summary_path(item, "per_unit", "exact_currency_payment_cost_rub"), "₽")),
                ("cny_payment_rate", "курс оплаты CNY/RUB", lambda item: _registry_number(_registry_header(item).get("cny_ledger_effective_rate"), suffix=" ₽/CNY", decimals=4)),
                ("customs_value_rub", "таможенная стоимость по ДТ, ₽", lambda item: _registry_money(_summary_path(item, "customs_declaration", "total_customs_value_rub"), "₽")),
                ("invoice_goods_value_rub_per_unit", "стоимость товара по инвойсу, ₽/шт", lambda item: _registry_money(_invoice_goods_value_rub_per_unit(item), "₽")),
                ("exact_landed_cost_per_unit_rub", "Точная себестоимость, ₽/шт", lambda item: _exact_landed_cost_cell(item)),
                ("production_average_cost_rub", "Средняя себестоимость: на производстве", lambda item: _functional_stage_cost_cell(item, "production")),
                ("china_to_ff_average_cost_rub", "Средняя себестоимость: Китай → FF", lambda item: _functional_stage_cost_cell(item, "china_to_ff")),
            ],
        ),
        (
            "fact_expenses",
            "G. Факт расходов",
            [
                ("expenses_completeness_status", "полнота расходов", lambda item: _expenses_completeness_cell(item)),
                ("invoice_fact_rub", "счета логиста ₽", lambda item: _registry_money(_summary_path(item, "invoices", "fact_rub"), "₽")),
                ("invoice_vat_rub", "НДС по счетам ₽", lambda item: _registry_money(_summary_path(item, "invoices", "vat_rub"), "₽")),
                ("customs_fee_rub", "ДТ сбор ₽", lambda item: _registry_money(_summary_path(item, "customs_declaration", "customs_fee_1010_rub"), "₽")),
                ("customs_duty_rub", "ДТ пошлина ₽", lambda item: _registry_money(_summary_path(item, "customs_declaration", "import_duty_2010_rub"), "₽")),
                ("customs_vat_rub", "ДТ НДС ₽", lambda item: _registry_money(_summary_path(item, "customs_declaration", "import_vat_5010_rub"), "₽")),
                ("customs_total_rub", "ДТ всего ₽", lambda item: _registry_money(_summary_path(item, "customs_declaration", "total_customs_payments_rub"), "₽")),
                ("customs_without_vat_rub", "таможня без НДС ₽", lambda item: _registry_money(_summary_path(item, "customs_declaration", "customs_payments_without_vat_rub"), "₽")),
                ("bank_fees_rub", "Комиссии банка, ₽", lambda item: _registry_money(_summary_path(item, "per_unit", "exact_bank_fees_rub"), "₽")),
                ("other_expenses_rub", "прочие расходы ₽", lambda item: _registry_blank()),
                ("fact_total_rub", "факт доставка+таможня ₽", lambda item: _registry_money(_summary_path(item, "per_unit", "fact_delivery_customs_total_rub"), "₽")),
                ("fact_total_rub_per_unit", "факт доставка+таможня ₽/шт", lambda item: _registry_money(_summary_path(item, "per_unit", "fact_delivery_customs_rub_per_unit"), "₽")),
            ],
        ),
        (
            "fact_normalized",
            "H. Нормализованные метрики факта / по ДТ",
            [
                ("fact_logistics_per_dt_kg", "факт: услуги логиста ₽/кг по весу ДТ", lambda item: _logistics_expense_quality_cell(item, _registry_money(_summary_path(item, "per_kg", "customs_weight", "logistics_invoice_rub_per_kg"), "₽"))),
                ("fact_customs_per_dt_kg", "факт: таможня ₽/кг по весу ДТ", lambda item: _registry_money(_summary_path(item, "per_kg", "customs_weight", "customs_payments_rub_per_kg"), "₽")),
                ("fact_total_per_dt_kg", "факт: доставка+таможня ₽/кг по весу ДТ", lambda item: _logistics_expense_quality_cell(item, _registry_money(_summary_path(item, "per_kg", "customs_weight", "delivery_customs_rub_per_kg"), "₽"))),
                ("fact_logistics_pct", "факт: услуги логиста, % от таможенной стоимости", lambda item: _logistics_expense_quality_cell(item, _registry_percent(_summary_path(item, "percent_of_value", "fact_customs_value", "logistics_pct")))),
                ("fact_customs_without_vat_pct", "факт: таможня без НДС, % от таможенной стоимости", lambda item: _registry_percent(_summary_path(item, "percent_of_value", "fact_customs_value", "customs_without_vat_pct"))),
                ("fact_customs_with_vat_pct", "факт: таможня с НДС, % от таможенной стоимости", lambda item: _registry_percent(_summary_path(item, "percent_of_value", "fact_customs_value", "customs_with_vat_pct"))),
                ("fact_total_pct", "факт: доставка+таможня, % от таможенной стоимости", lambda item: _logistics_expense_quality_cell(item, _registry_percent(_summary_path(item, "percent_of_value", "fact_customs_value", "delivery_customs_pct")))),
            ],
        ),
        (
            "documents",
            "I. Документы",
            [
                ("has_quote", "есть КП", lambda item: _registry_bool(bool(_registry_doc(item, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE)))),
                ("has_invoices", "есть счета логиста", lambda item: _registry_bool(bool(_registry_docs(item, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE)))),
                ("has_customs", "есть ДТ", lambda item: _registry_bool(bool(_registry_doc(item, FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION)))),
                ("has_other_expenses", "есть прочие расходы", lambda item: _registry_bool(False)),
                ("needs_review_count", "needs_review count", lambda item: _registry_number(_needs_review_count(item), decimals=0)),
                ("parse_warnings_count", "parse warnings / needs_review count", lambda item: _registry_text(_parse_warning_status(item))),
            ],
        ),
    ]


def _registry_sort_key(context: Mapping[str, Any]) -> tuple[str, str, str, str]:
    header = _registry_header(context)
    invoice_date = _date_part(header.get("invoice_date"))
    shipment_date = _strict_date_part(header.get("shipment_date"))
    created_at = _date_part(header.get("created_at"))
    return (invoice_date or shipment_date or created_at or "9999-99-99", created_at or "", str(header.get("invoice_no") or ""), str(header.get("shipment_id") or ""))


def _registry_column(context: Mapping[str, Any]) -> dict[str, Any]:
    header = _registry_header(context)
    shipment_id = str(context.get("shipment_id") or header.get("shipment_id") or "")
    invoice_no = str(header.get("invoice_no") or "").strip()
    invoice_date = _date_part(header.get("invoice_date"))
    shipment_date = _date_part(header.get("shipment_date"))
    return {
        "shipment_id": shipment_id,
        "title": invoice_no or shipment_id,
        "subtitle": invoice_date or shipment_date or _date_part(header.get("created_at")),
        "invoice_no": invoice_no,
        "invoice_date": invoice_date,
        "shipment_date": shipment_date,
        "planned_shipment_date": shipment_date,
        "actual_shipment_date": _strict_date_part(header.get("actual_shipment_date")),
        "actual_ff_acceptance_date": _strict_date_part(header.get("actual_ff_acceptance_date")),
        "order_status": header.get("order_status") or "",
        "order_status_label": header.get("order_status_label") or "",
        "order_status_date": header.get("order_status_date") or "",
        "order_status_display": header.get("order_status_display") or "",
        "order_status_tooltip": header.get("order_status_tooltip") or "",
        "order_status_source": header.get("order_status_source") or "",
        "order_status_exception": header.get("order_status_exception") or "",
        "order_status_date_known": bool(header.get("order_status_date_known")),
        "order_status_warnings": list(header.get("order_status_warnings") or []),
        "expenses_complete": bool(header.get("expenses_complete")),
    }


def _registry_header(context: Mapping[str, Any]) -> dict[str, Any]:
    return dict(context.get("header") or {})


def _invoice_amount_cell(context: Mapping[str, Any]) -> dict[str, Any]:
    header = _registry_header(context)
    currency = str(header.get("currency") or "").strip() or "CNY"
    return _registry_money(header.get("invoice_amount_total"), currency)


def _goods_quantity_for_invoice_cost(context: Mapping[str, Any]) -> Decimal | None:
    packing_quantity = _positive_decimal(_summary_path(context, "packing_list", "total_quantity"))
    if packing_quantity is not None:
        return packing_quantity
    return _positive_decimal(_summary_path(context, "per_unit", "total_units"))


def _invoice_goods_value_rub_per_unit(context: Mapping[str, Any]) -> Decimal | None:
    payment_cost = _positive_decimal(_summary_path(context, "per_unit", "exact_currency_payment_cost_rub"))
    quantity = _goods_quantity_for_invoice_cost(context)
    return _safe_div(payment_cost, quantity)


def _packing_list_density(context: Mapping[str, Any]) -> Decimal | None:
    weight = _positive_decimal(_summary_path(context, "packing_list", "total_gross_weight_kg"))
    volume = _positive_decimal(_summary_path(context, "packing_list", "total_volume_m3"))
    return _safe_div(weight, volume)


def _packing_list_units_per_kg(context: Mapping[str, Any]) -> Decimal | None:
    quantity = _positive_decimal(_summary_path(context, "packing_list", "total_quantity"))
    weight = _positive_decimal(_summary_path(context, "packing_list", "total_gross_weight_kg"))
    return _safe_div(quantity, weight)


def _customs_units_per_kg_from_packing_list(context: Mapping[str, Any]) -> Decimal | None:
    quantity = _positive_decimal(_summary_path(context, "packing_list", "total_quantity"))
    weight = _positive_decimal(_summary_path(context, "customs_declaration", "gross_weight_kg"))
    return _safe_div(quantity, weight)


def _expenses_complete(context: Mapping[str, Any]) -> bool:
    return bool(_registry_header(context).get("expenses_complete"))


def _expenses_completeness_cell(context: Mapping[str, Any]) -> dict[str, Any]:
    is_complete = _expenses_complete(context)
    cell = _registry_cell(
        is_complete,
        "Расходы учтены" if is_complete else "Расходы не учтены полностью",
    )
    cell["type"] = "expenses-completeness"
    cell["status"] = "complete" if is_complete else "incomplete"
    return cell


def _exact_landed_cost_cell(context: Mapping[str, Any]) -> dict[str, Any]:
    cell = _registry_money(_summary_path(context, "per_unit", "exact_landed_cost_per_unit_rub"), "₽")
    canonical_status = str(
        _summary_path(context, "per_unit", "exact_cost_status") or "unavailable"
    )
    if canonical_status == "ok":
        canonical_status = "provisional"
    if canonical_status == "unavailable":
        cell = _registry_blank()
    cell["status"] = canonical_status
    blockers = _summary_path(context, "per_unit", "exact_cost_blockers")
    warnings = _summary_path(context, "per_unit", "exact_cost_warnings")
    if blockers:
        cell["note"] = "; ".join(str(item) for item in blockers)
    elif canonical_status == "provisional":
        cell["note"] = (
            "; ".join(str(item) for item in (warnings or []))
            or "Предварительно: active functional version ещё не сертифицирована."
        )
    elif canonical_status == "certified":
        cell["note"] = "Актуальные source/calculation fingerprints сертифицированы."
    return cell


def _functional_stage_cost_cell(context: Mapping[str, Any], stage: str) -> dict[str, Any]:
    state = _summary_path(context, "functional_stage_costs", stage)
    if not isinstance(state, Mapping):
        return _registry_blank()
    stage_status = str(state.get("status") or "")
    if stage_status == "not_applicable":
        cell = _registry_cell(None, "Не применяется: поставка уже на ФФ")
        cell["status"] = "not_applicable"
        cell["note"] = str(state.get("reason") or cell["display"])
        return cell
    if stage_status in {"queued", "running"}:
        cell = _registry_cell(None, "Ожидает пересчёта")
        cell["status"] = stage_status
        cell["note"] = str(state.get("reason") or "Targeted functional replay ещё не завершён.")
        return cell
    if stage_status in {"error", "stale", "unavailable"}:
        blocker = str(state.get("blocker") or state.get("reason") or "Себестоимость стадии недоступна")
        cell = _registry_cell(None, blocker)
        cell["status"] = stage_status
        cell["note"] = blocker
        return cell
    cell = _registry_money(state.get("average_unit_cost_rub"), "₽")
    if cell.get("value") is not None:
        cell["status"] = "certified" if bool(state.get("certified")) else "provisional"
        cell["quality"] = ",".join(str(item) for item in state.get("quality") or [])
        cell["note"] = (
            "Актуальная functional version сертифицирована."
            if bool(state.get("certified"))
            else "Предварительно: active functional version ещё не сертифицирована."
        )
    return cell


def _logistics_expense_quality_cell(context: Mapping[str, Any], cell: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(cell or _registry_blank())
    if payload.get("value") is None:
        return payload
    payload["depends_on_expenses_complete"] = True
    payload["expense_dependency"] = "logistics"
    if not _expenses_complete(context):
        payload["status"] = "partial"
        payload["quality"] = "partial_expenses"
        payload["note"] = "Значение рассчитано на неполной базе расходов: услуги логиста ещё не отмечены полными."
    return payload


def _quote_rub_cell(
    context: Mapping[str, Any],
    value: Any,
    currency: str,
    *,
    waiting_status: bool = False,
    waiting_allowed: bool = True,
) -> dict[str, Any]:
    if not _quote_document_present(context):
        return _quote_document_missing_cell()
    cell = _registry_money(value, currency)
    if cell.get("value") is None:
        note = _quote_rub_unavailable_note(context)
        if note:
            sanity_rejected = _quote_rate_sanity_rejected(context)
            if sanity_rejected:
                cell = _registry_cell(None, "ждём счета" if waiting_status and waiting_allowed else "курс не подтверждён")
                if waiting_status and waiting_allowed:
                    note = (
                        f"{note} Рублёвый расчёт КП появится после загрузки всех счетов логиста "
                        "и прохождения sanity-check курса."
                    )
            else:
                cell = _registry_cell(None, "ждём счета")
            cell["status"] = "warning"
            cell["quality"] = "quote_rate_unavailable"
            cell["source_status"] = "quote_rate_unavailable"
            cell["reason"] = _quote_rate_unavailable_reason(context)
            cell["note"] = note
    return cell


def _quote_rate_sanity_rejected(context: Mapping[str, Any]) -> bool:
    return dict(_summary_path(context, "quote_invoice_match") or {}).get("rate_sanity_status") == "rejected"


def _quote_rate_unavailable_reason(context: Mapping[str, Any]) -> str:
    match = dict(_summary_path(context, "quote_invoice_match") or {})
    return str(match.get("rate_sanity_reason") or match.get("status") or "quote_rate_unavailable")


def _quote_rub_unavailable_note(context: Mapping[str, Any]) -> str:
    match = dict(_summary_path(context, "quote_invoice_match") or {})
    if match.get("rate_sanity_status") == "rejected":
        reason = str(match.get("rate_sanity_reason") or "rate_sanity_rejected")
        rejected = _registry_number(match.get("rejected_implied_rate"), decimals=2).get("display") or "—"
        cbr = _registry_number(match.get("cbr_usd_rate_on_invoice_date"), decimals=2).get("display") or "—"
        return f"Рублёвые КП-метрики скрыты: расчётный курс не прошёл sanity-check ({reason}; implied {rejected} против CBR {cbr})."
    status = str(match.get("status") or "")
    if status in {"rate_pending", "needs_review"}:
        warnings = _string_list(match.get("warnings"))
        if warnings:
            return warnings[0]
    return ""


def _registry_summary(context: Mapping[str, Any]) -> dict[str, Any]:
    return dict(context.get("summary") or {})


def _summary_path(context: Mapping[str, Any], *path: str) -> Any:
    current: Any = _registry_summary(context)
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _registry_docs(context: Mapping[str, Any], document_type: str) -> list[dict[str, Any]]:
    return [
        dict(document)
        for document in context.get("documents") or []
        if isinstance(document, Mapping) and str(document.get("document_type") or "") == document_type
    ]


def _registry_doc(context: Mapping[str, Any], document_type: str) -> dict[str, Any]:
    docs = _registry_docs(context, document_type)
    return docs[0] if docs else {}


def _registry_quote_meta(context: Mapping[str, Any]) -> dict[str, Any]:
    return dict(_registry_doc(context, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE).get("normalized_parse") or {})


def _quote_document_present(context: Mapping[str, Any]) -> bool:
    return bool(_registry_doc(context, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE))


def _registry_status_cell(
    display: str,
    *,
    status: str = "",
    quality: str = "",
    source_status: str = "",
    reason: str = "",
    note: str = "",
) -> dict[str, Any]:
    cell = _registry_cell(None, display)
    if status:
        cell["status"] = status
    if quality:
        cell["quality"] = quality
    if source_status:
        cell["source_status"] = source_status
    if reason:
        cell["reason"] = reason
    if note:
        cell["note"] = note
    return cell


def _quote_document_missing_cell() -> dict[str, Any]:
    return _registry_status_cell(
        "нет КП",
        quality="quote_document_missing",
        source_status="quote_document_missing",
        reason="quote_document_missing",
        note="КП или финансовый документ не загружен / не сопоставлен с заказом",
    )


def _quote_field_source_status(context: Mapping[str, Any], field_key: str) -> str:
    return str(_registry_quote_meta(context).get(f"{field_key}_source_status") or "")


def _quote_field_unavailable_cell(context: Mapping[str, Any], field_key: str, *, cny: bool = False) -> dict[str, Any]:
    if not _quote_document_present(context):
        return _quote_document_missing_cell()
    source_status = _quote_field_source_status(context, field_key)
    if source_status == QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR:
        return _registry_status_cell(
            "ошибка парсинга КП",
            status="warning",
            quality="quote_parse_error",
            source_status=source_status,
            reason=f"{field_key}_parse_error",
            note="Поле найдено в КП, но не распознано parser-ом",
        )
    note = "В КП не указана стоимость груза в CNY/юанях" if cny else "В КП не указано это значение"
    return _registry_status_cell(
        "нет в КП",
        quality="quote_field_missing",
        source_status=source_status or "quote_field_missing",
        reason=f"{field_key}_missing",
        note=note,
    )


def _quote_money_cell(context: Mapping[str, Any], value: Any, currency: str, field_key: str) -> dict[str, Any]:
    cell = _registry_money(value, currency)
    if cell.get("value") is not None:
        return cell
    return _quote_field_unavailable_cell(context, field_key)


def _quote_number_cell(
    context: Mapping[str, Any],
    value: Any,
    field_key: str,
    *,
    suffix: str = "",
    decimals: int = 2,
) -> dict[str, Any]:
    cell = _registry_number(value, suffix=suffix, decimals=decimals)
    if cell.get("value") is not None:
        return cell
    return _quote_field_unavailable_cell(context, field_key)


def _quote_cargo_usd_cell(context: Mapping[str, Any]) -> dict[str, Any]:
    cell = _registry_money(_summary_path(context, "quote", "estimated_cargo_value_usd"), "USD")
    if cell.get("value") is not None:
        return cell
    return _quote_field_unavailable_cell(context, "estimated_cargo_value_usd")


def _quote_cargo_cny_cell(context: Mapping[str, Any]) -> dict[str, Any]:
    cell = _registry_money(_registry_quote_meta(context).get("estimated_cargo_value_cny"), "CNY")
    if cell.get("value") is not None:
        return cell
    return _quote_field_unavailable_cell(context, "estimated_cargo_value_cny", cny=True)


def _registry_customs_meta(context: Mapping[str, Any]) -> dict[str, Any]:
    return dict(_registry_doc(context, FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION).get("normalized_parse") or {})


def _registry_logistics_vendor(context: Mapping[str, Any]) -> str:
    for document_type in (FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE):
        doc = _registry_doc(context, document_type)
        if doc.get("vendor"):
            return str(doc.get("vendor") or "")
    return ""


def _registry_route(context: Mapping[str, Any]) -> str:
    for doc in _registry_docs(context, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE):
        if doc.get("route"):
            return str(doc.get("route") or "")
    quote = _registry_quote_meta(context)
    origin = str(quote.get("origin") or "").strip()
    destination = str(quote.get("destination") or "").strip()
    return " -> ".join(part for part in (origin, destination) if part)


def _registry_document_status(context: Mapping[str, Any]) -> str:
    documents = [dict(item) for item in context.get("documents") or [] if isinstance(item, Mapping)]
    if not documents:
        return "Документы заказа не загружены"
    types = {
        "КП": bool(_registry_doc(context, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE)),
        "счета": bool(_registry_docs(context, FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE)),
        "ДТ": bool(_registry_doc(context, FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION)),
    }
    warnings_count = _parse_warnings_count(context)
    status = ", ".join(label for label, present in types.items() if present) or "нет распознанных типов"
    if warnings_count:
        status += f" · warnings: {warnings_count}"
    return status


def _quote_delivery_days_display(context: Mapping[str, Any]) -> str:
    quote = _registry_quote_meta(context)
    min_days = _int_or_none(quote.get("delivery_days_min"))
    max_days = _int_or_none(quote.get("delivery_days_max"))
    if min_days and max_days:
        return f"{min_days}-{max_days} дн."
    if min_days:
        return f"{min_days} дн."
    return ""


def _production_start_date(context: Mapping[str, Any]) -> str:
    header = _registry_header(context)
    return _date_part(header.get("invoice_date")) or _date_part(header.get("created_at"))


def _production_duration_cell(context: Mapping[str, Any], kind: str) -> dict[str, Any]:
    header = _registry_header(context)
    start = _production_start_date(context)
    if kind == "actual":
        end = _strict_date_part(header.get("actual_shipment_date"))
        label = "Фактический срок производства"
    else:
        end = _strict_date_part(header.get("shipment_date"))
        label = "Плановый срок производства"
    return _duration_cell(
        start,
        end,
        label=label,
        negative_note="Отрицательный срок производства: проверьте дату invoice/order и дату отгрузки.",
    )


def _days_to_customs_declaration(context: Mapping[str, Any]) -> Decimal | None:
    duration = _days_to_customs_declaration_raw(context)
    if duration is None or duration < 0:
        return None
    return duration


def _days_to_customs_declaration_cell(context: Mapping[str, Any]) -> dict[str, Any]:
    header = _registry_header(context)
    start = _strict_date_part(header.get("shipment_date"))
    end = _customs_declaration_date(context)
    return _duration_cell(
        start,
        end,
        label="Срок до ДТ / таможни",
        negative_note="Отрицательный срок до ДТ: проверьте match/date ДТ и плановую дату отгрузки.",
    )


def _days_to_customs_declaration_raw(context: Mapping[str, Any]) -> Decimal | None:
    header = _registry_header(context)
    start = _strict_date_part(header.get("shipment_date"))
    end = _customs_declaration_date(context)
    return _duration_days(start, end)


def _customs_declaration_date(context: Mapping[str, Any]) -> str:
    customs = _registry_customs_meta(context)
    return _date_part(customs.get("document_date") or customs.get("declaration_date"))


def _duration_cell(
    start: str,
    end: str,
    *,
    label: str,
    negative_note: str,
) -> dict[str, Any]:
    duration = _duration_days(start, end)
    if duration is None:
        return _registry_blank()
    if duration < 0:
        cell = _registry_blank()
        cell["status"] = "warning"
        cell["quality"] = "suspicious_negative_duration"
        cell["note"] = f"{negative_note} Использованы даты: start={start}, end={end}."
        cell["source_dates"] = {"start": start, "end": end, "label": label}
        return cell
    cell = _registry_number(duration, suffix=" дн.", decimals=0)
    cell["source_dates"] = {"start": start, "end": end, "label": label}
    return cell


def _duration_days(start: str, end: str) -> Decimal | None:
    if not start or not end:
        return None
    try:
        return Decimal(str((date.fromisoformat(end) - date.fromisoformat(start)).days))
    except ValueError:
        return None


def _actual_delivery_days(context: Mapping[str, Any]) -> Decimal | None:
    header = _registry_header(context)
    start = _strict_date_part(header.get("actual_shipment_date"))
    end = _strict_date_part(header.get("actual_ff_acceptance_date"))
    if not start or not end:
        return None
    try:
        return Decimal(str((date.fromisoformat(end) - date.fromisoformat(start)).days))
    except ValueError:
        return None


def _registry_date_warnings(contexts: list[Mapping[str, Any]]) -> list[str]:
    labels = {
        "shipment_date": "Плановая дата отгрузки",
        "actual_shipment_date": "Фактическая дата отгрузки",
        "actual_ff_acceptance_date": "Фактическая дата приёмки на ФФ",
    }
    warnings: list[str] = []
    for context in contexts:
        header = _registry_header(context)
        shipment_label = str(header.get("invoice_no") or header.get("shipment_id") or context.get("shipment_id") or "supplier shipment")
        for field_name, label in labels.items():
            raw = str(header.get(field_name) or "").strip()
            if not raw:
                continue
            if not _strict_date_part(raw):
                warnings.append(f"{shipment_label}: {label} has invalid date value {raw!r}; cell rendered as —.")
        production_start = _production_start_date(context)
        planned_production_end = _strict_date_part(header.get("shipment_date"))
        actual_production_end = _strict_date_part(header.get("actual_shipment_date"))
        days_to_customs_start = _strict_date_part(header.get("shipment_date"))
        days_to_customs_end = _customs_declaration_date(context)
        negative_checks = [
            (
                "Плановый срок производства",
                production_start,
                planned_production_end,
                "invoice_date/created_at -> shipment_date",
            ),
            (
                "Фактический срок производства",
                production_start,
                actual_production_end,
                "invoice_date/created_at -> actual_shipment_date",
            ),
            (
                "Срок до ДТ / таможни",
                days_to_customs_start,
                days_to_customs_end,
                "shipment_date -> customs declaration date",
            ),
        ]
        for label, start, end, source in negative_checks:
            duration = _duration_days(start, end)
            if duration is not None and duration < 0:
                warnings.append(
                    f"{shipment_label}: {label} is negative ({duration} дн.; {source}; "
                    f"start={start}, end={end}); cell rendered as — and requires source-date review."
                )
    return _dedupe_strings(warnings)


def _quote_component_per_kg(context: Mapping[str, Any], component: str) -> Decimal | None:
    summary = _registry_summary(context)
    quote = dict(summary.get("quote") or {})
    rate = _parse_decimal(_summary_path(context, "quote_invoice_match", "estimated_bank_rate_on_quote_date"))
    weight = _parse_decimal(quote.get("gross_weight_kg"))
    if rate is None or weight is None or weight == 0:
        return None
    if component == "logistics":
        usd = _parse_decimal(quote.get("logistics_usd"))
    elif component == "customs":
        usd = _parse_decimal(quote.get("customs_payments_usd"))
    else:
        usd = _parse_decimal(quote.get("total_usd"))
    return _safe_div(usd * rate if usd is not None else None, weight)


def _quote_component_per_quote_kg_usd(context: Mapping[str, Any], component: str) -> Decimal | None:
    usd = _quote_component_usd(context, component)
    weight = _positive_decimal(_summary_path(context, "quote", "gross_weight_kg"))
    return _safe_div(usd, weight)


def _quote_component_usd(context: Mapping[str, Any], component: str) -> Decimal | None:
    if component == "logistics":
        return _parse_decimal(_summary_path(context, "quote", "logistics_usd"))
    if component == "customs":
        return _parse_decimal(_summary_path(context, "quote", "customs_payments_usd"))
    return _parse_decimal(_summary_path(context, "quote", "total_usd"))


def _quote_component_per_quote_kg_waiting_available(context: Mapping[str, Any], component: str) -> bool:
    return (
        _quote_component_usd(context, component) is not None
        and _positive_decimal(_summary_path(context, "quote", "gross_weight_kg")) is not None
    )


def _quote_total_per_unit_waiting_available(context: Mapping[str, Any]) -> bool:
    return (
        _quote_component_usd(context, "total") is not None
        and _positive_decimal(_summary_path(context, "per_unit", "total_units")) is not None
    )


def _needs_review_count(context: Mapping[str, Any]) -> int:
    return sum(1 for document in context.get("documents") or [] if isinstance(document, Mapping) and str(document.get("parse_status") or "") == FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW)


def _parse_warnings_count(context: Mapping[str, Any]) -> int:
    count = 0
    for document in context.get("documents") or []:
        if isinstance(document, Mapping):
            count += len(_string_list(document.get("warnings")))
    count += len(_string_list(_registry_summary(context).get("warnings")))
    return count


def _parse_warning_status(context: Mapping[str, Any]) -> str:
    needs_review = _needs_review_count(context)
    warnings_count = _parse_warnings_count(context)
    if needs_review or warnings_count:
        return f"needs_review: {needs_review}; warnings: {warnings_count}"
    return "нет"


def _registry_cell(value: Any, display: str) -> dict[str, Any]:
    return {"value": value, "display": display or "—"}


def _registry_blank() -> dict[str, Any]:
    return _registry_cell(None, "—")


def _registry_text(value: Any) -> dict[str, Any]:
    text = str(value or "").strip()
    return _registry_cell(text or None, text or "—")


def _registry_bool(value: bool) -> dict[str, Any]:
    return _registry_cell(bool(value), "Да" if value else "Нет")


def _registry_date(value: Any) -> dict[str, Any]:
    normalized = _date_part(value)
    return _registry_cell(normalized or None, normalized or "—")


def _registry_strict_date(value: Any) -> dict[str, Any]:
    normalized = _strict_date_part(value)
    return _registry_cell(normalized or None, normalized or "—")


def _registry_number(value: Any, *, suffix: str = "", decimals: int = 2, signed: bool = False) -> dict[str, Any]:
    decimal_value = _parse_decimal(value)
    if decimal_value is None:
        return _registry_blank()
    quant = Decimal("1") if decimals <= 0 else Decimal("1").scaleb(-decimals)
    rounded = decimal_value.quantize(quant, rounding=ROUND_HALF_UP)
    display = f"{rounded:,.{max(decimals, 0)}f}".replace(",", " ")
    if decimals <= 0:
        display = str(int(rounded))
    if signed and rounded > 0:
        display = "+" + display
    return _registry_cell(_decimal_to_float(decimal_value), display + suffix)


def _registry_money(value: Any, currency: str) -> dict[str, Any]:
    decimal_value = _parse_decimal(value)
    if decimal_value is None:
        return _registry_blank()
    suffix = f" {currency}" if currency else ""
    return _registry_number(decimal_value, suffix=suffix, decimals=2)


def _registry_percent(value: Any) -> dict[str, Any]:
    decimal_value = _parse_decimal(value)
    if decimal_value is None:
        return _registry_blank()
    return _registry_number(decimal_value, suffix="%", decimals=2)


def _date_part(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "T" in raw:
        raw = raw.split("T", 1)[0]
    return _optional_iso_date(raw) or raw[:10]


def _strict_date_part(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "T" in raw:
        raw = raw.split("T", 1)[0]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return ""
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return ""


def _dec(value: Any) -> Decimal | None:
    return _parse_decimal(value)


def financial_documents_path(supplier_order_id: str) -> str:
    return f"/v1/sheet-vitrina-v1/supply/supplier-shipments/{supplier_order_id}/financial-documents"


def financial_document_path(supplier_order_id: str, document_id: str) -> str:
    return f"{financial_documents_path(supplier_order_id)}/{document_id}"


def financial_document_download_path(supplier_order_id: str, document_id: str) -> str:
    if not supplier_order_id or not document_id:
        return ""
    return f"{financial_document_path(supplier_order_id, document_id)}/file"


QUOTE_CARGO_VALUE_SOURCE_PARSED = "parsed"
QUOTE_CARGO_VALUE_SOURCE_MISSING = "missing"
QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR = "parse_error"

_QUOTE_CARGO_VALUE_NUMBER_PATTERN = r"([0-9][0-9\s.,]*[0-9]|[0-9])"
_QUOTE_CARGO_VALUE_USD_ALIAS_PATTERN = r"(?:USD|US\$|долл\.?\s*(?:США)?|доллар(?:ов|а|ы)?)"
_QUOTE_CARGO_VALUE_CNY_ALIAS_PATTERN = r"(?:CNY|RMB|CN¥|¥|юан(?:ей|я|ь)?|юань)"


def _quote_estimated_cargo_value_segment(text: str) -> str:
    match = re.search(r"(Оценочная\s+стоимость\s+груза[^\n\r]*)", text, flags=re.I)
    return _clean_value(match.group(1)) if match else ""


def _parse_quote_estimated_cargo_value_usd(segment: str) -> tuple[Decimal | None, str]:
    if not segment:
        return None, QUOTE_CARGO_VALUE_SOURCE_MISSING
    if not re.search(_QUOTE_CARGO_VALUE_USD_ALIAS_PATTERN, segment, flags=re.I):
        return None, QUOTE_CARGO_VALUE_SOURCE_MISSING
    alias_before_amount = re.search(
        rf"{_QUOTE_CARGO_VALUE_USD_ALIAS_PATTERN}\s*[:\-]?\s*{_QUOTE_CARGO_VALUE_NUMBER_PATTERN}(?=\s*(?:USD|US\$|или|$))",
        segment,
        flags=re.I,
    )
    amount_before_alias = re.search(
        rf"{_QUOTE_CARGO_VALUE_NUMBER_PATTERN}\s*(?:USD|US\$)(?=\s*(?:или|$))",
        segment,
        flags=re.I,
    )
    match = alias_before_amount or amount_before_alias
    if not match:
        return None, QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR
    value = _parse_decimal(match.group(1))
    return value, QUOTE_CARGO_VALUE_SOURCE_PARSED if value is not None else QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR


def _parse_quote_estimated_cargo_value_cny(segment: str) -> tuple[Decimal | None, str]:
    if not segment:
        return None, QUOTE_CARGO_VALUE_SOURCE_MISSING
    if not re.search(_QUOTE_CARGO_VALUE_CNY_ALIAS_PATTERN, segment, flags=re.I):
        return None, QUOTE_CARGO_VALUE_SOURCE_MISSING
    amount_before_alias = re.search(
        rf"(?:или\s*)?{_QUOTE_CARGO_VALUE_NUMBER_PATTERN}\s*{_QUOTE_CARGO_VALUE_CNY_ALIAS_PATTERN}",
        segment,
        flags=re.I,
    )
    alias_before_amount = re.search(
        rf"{_QUOTE_CARGO_VALUE_CNY_ALIAS_PATTERN}\s*[:\-]?\s*{_QUOTE_CARGO_VALUE_NUMBER_PATTERN}",
        segment,
        flags=re.I,
    )
    match = amount_before_alias or alias_before_amount
    if not match:
        return None, QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR
    value = _parse_decimal(match.group(1))
    return value, QUOTE_CARGO_VALUE_SOURCE_PARSED if value is not None else QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR


def _parse_logistics_quote(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    quote_date = _parse_date(_first_match(text, r"г\.\s*Москва\s+(\d{1,2}\.\d{1,2}\.\d{4})"))
    tariff = _first_match(text, r"тарифу\s+[«\"]([^»\"]+)[»\"]") or _first_match(text, r"Название тарифа:\s*[«\"]([^»\"]+)[»\"]")
    delivery_min, delivery_max = _parse_delivery_days(tariff or text)
    amounts = _extract_quote_amounts(text)
    total_quote_usd = _parse_decimal(_first_match(text, r"ИТОГО:\s*(?:\n|\s)*([\d .,]+)\s*USD"))
    if total_quote_usd is None or total_quote_usd == 0:
        total_quote_usd = amounts.get("total_quote_usd")
    if total_quote_usd is None:
        total_quote_usd = _parse_decimal(_first_match(text[:900], r"(?m)^\s*([\d .,]+)\s*USD\s*$"))
    missing_required = _missing_required_quote_amounts(amounts, total_quote_usd)
    quote_logistics_component = _sum_decimal(amounts.get(key) for key in QUOTE_LOGISTICS_COMPONENT_CATEGORIES)
    quote_customs_component = _parse_decimal(amounts.get(EXPENSE_CATEGORY_CUSTOMS_PAYMENTS))
    quote_core_sum = _sum_decimal(amounts.get(key) for key in QUOTE_CORE_AMOUNT_CATEGORIES)
    cargo_value_segment = _quote_estimated_cargo_value_segment(text)
    estimated_cargo_value_usd, estimated_cargo_value_usd_status = _parse_quote_estimated_cargo_value_usd(cargo_value_segment)
    estimated_cargo_value_cny, estimated_cargo_value_cny_status = _parse_quote_estimated_cargo_value_cny(cargo_value_segment)
    if estimated_cargo_value_usd_status == QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR:
        warnings.append("Оценочная стоимость груза USD найдена в КП, но не распознана")
    if estimated_cargo_value_cny_status == QUOTE_CARGO_VALUE_SOURCE_PARSE_ERROR:
        warnings.append("Оценочная стоимость груза CNY найдена в КП, но не распознана")
    normalized = {
        "vendor": "Transitplus International Ltd" if "Transitplus International Ltd" in text else "Transitplus",
        "quote_date": quote_date,
        "document_date": quote_date,
        "cargo_name": _normalize_cargo_name(_first_match(text, r"Наименование груза:\s*([^\n\r]+)")),
        "tariff": tariff,
        "origin": _normalize_route_place(_first_match(text, r"Город отправки:\s*([^\n\r]+)")),
        "destination": _normalize_route_place(_first_match(text, r"Пункт назначения:\s*([^\n\r]+)")),
        "delivery_days_min": delivery_min,
        "delivery_days_max": delivery_max,
        "gross_weight_kg": _decimal_to_float(_parse_decimal(_first_match(text, r"Вес брутто,\s*кг\.?\s*([\d .,]+)"))),
        "net_weight_kg": _decimal_to_float(_parse_decimal(_first_match(text, r"Вес нетто,\s*кг:?\s*([\d .,]+)"))),
        "volume_m3": _decimal_to_float(_parse_decimal(_first_match(text, r"Объем,\s*м3\s*([\d .,]+)"))),
        "estimated_cargo_value_usd": _decimal_to_float(estimated_cargo_value_usd),
        "estimated_cargo_value_usd_source_status": estimated_cargo_value_usd_status,
        "estimated_cargo_value_cny": _decimal_to_float(estimated_cargo_value_cny),
        "estimated_cargo_value_cny_source_status": estimated_cargo_value_cny_status,
        "total_amount": _decimal_to_float(total_quote_usd),
        "total_quote_usd": _decimal_to_float(total_quote_usd),
        "currency": "USD",
        "payment_rate_policy": "курс Банка ВТБ на дату выставления счёта" if "Банка ВТБ" in text else "",
        "validity_days": _int_or_none(_first_match(text, r"действительно в течение\s+(\d+)\s+календар")),
        "delivery_cost_usd": _decimal_to_float(_parse_decimal(amounts.get(EXPENSE_CATEGORY_DELIVERY))),
        "customs_payments_and_fees_usd": _decimal_to_float(_parse_decimal(amounts.get(EXPENSE_CATEGORY_CUSTOMS_PAYMENTS))),
        "ecological_fee_usd": _decimal_to_float(_parse_decimal(amounts.get(EXPENSE_CATEGORY_ECOLOGICAL_FEE))),
        "brokerage_services_usd": _decimal_to_float(_parse_decimal(amounts.get(EXPENSE_CATEGORY_BROKERAGE))),
        "company_commission_usd": _decimal_to_float(_parse_decimal(amounts.get(EXPENSE_CATEGORY_COMPANY_COMMISSION))),
        "insurance_usd": _decimal_to_float(_parse_decimal(amounts.get(EXPENSE_CATEGORY_INSURANCE))),
        "quote_logistics_component_usd": _decimal_to_float(quote_logistics_component),
        "quote_customs_component_usd": _decimal_to_float(quote_customs_component),
        "quote_core_amounts_sum_usd": _decimal_to_float(quote_core_sum),
        "quote_required_amounts_complete": not missing_required,
        "quote_missing_required_amounts": missing_required,
    }
    lines = [
        _expense_line(
            category=EXPENSE_CATEGORY_DELIVERY,
            stage="international_transport",
            description="Стоимость доставки по КП",
            amount=amounts.get(EXPENSE_CATEGORY_DELIVERY),
            currency="USD",
            included_in_logistics_efficiency=True,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_CUSTOMS_PAYMENTS,
            stage="customs_estimate",
            description="Таможенные платежи и сборы по КП",
            amount=amounts.get(EXPENSE_CATEGORY_CUSTOMS_PAYMENTS),
            currency="USD",
            included_in_customs_total=True,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_ECOLOGICAL_FEE,
            stage="customs_estimate",
            description="Экологический сбор по КП",
            amount=amounts.get(EXPENSE_CATEGORY_ECOLOGICAL_FEE),
            currency="USD",
            included_in_customs_total=True,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_BROKERAGE,
            stage="customs_services",
            description="Брокерские услуги по КП",
            amount=amounts.get(EXPENSE_CATEGORY_BROKERAGE),
            currency="USD",
            included_in_logistics_efficiency=True,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_COMPANY_COMMISSION,
            stage="logistics_services",
            description="Комиссия компании по КП",
            amount=amounts.get(EXPENSE_CATEGORY_COMPANY_COMMISSION),
            currency="USD",
            included_in_logistics_efficiency=True,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_INSURANCE,
            stage="insurance",
            description="Страхование по КП",
            amount=amounts.get(EXPENSE_CATEGORY_INSURANCE),
            currency="USD",
            included_in_logistics_efficiency=True,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_PERMISSION_DOCS,
            stage="documents",
            description="Оформление разрешительной документации",
            amount=amounts.get(EXPENSE_CATEGORY_PERMISSION_DOCS, Decimal("0")),
            currency="USD",
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_PACKAGING,
            stage="packaging",
            description="Стоимость дополнительной упаковки",
            amount=amounts.get(EXPENSE_CATEGORY_PACKAGING),
            currency="USD",
            status=EXPENSE_LINE_STATUS_NEEDS_REVIEW if amounts.get(EXPENSE_CATEGORY_PACKAGING) is None else EXPENSE_LINE_STATUS_PARSED,
            confidence=0.5 if amounts.get(EXPENSE_CATEGORY_PACKAGING) is None else 0.9,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_EXPORT_DOCS,
            stage="documents",
            description="Стоимость оформления экспортных документов; возможно, не включено",
            amount=None,
            currency="USD",
            status=EXPENSE_LINE_STATUS_POSSIBLE_NOT_INCLUDED,
            confidence=0.7,
            raw={"possible_range_usd": amounts.get(EXPENSE_CATEGORY_EXPORT_DOCS)},
        ),
    ]
    if amounts.get(EXPENSE_CATEGORY_EXPORT_DOCS):
        normalized["export_docs_possible_range_usd"] = amounts.get(EXPENSE_CATEGORY_EXPORT_DOCS)
        warnings.append("Export documents cost is possible/not included and must be reviewed before adding to totals")
    if missing_required:
        warnings.append("Quote parser did not find required amount(s): " + ", ".join(missing_required))
    if total_quote_usd is not None and quote_core_sum is not None and not missing_required:
        if abs(quote_core_sum - total_quote_usd) > Decimal("0.01"):
            warnings.append(
                "Quote parser needs review: core amount sum "
                f"{_decimal_to_display(quote_core_sum)} does not match total {_decimal_to_display(total_quote_usd)}"
            )
    return normalized, lines, warnings


def _parse_logistics_invoice(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    number = _first_match(text, r"Сч[её]т на оплату №\s*([0-9]+)")
    invoice_date = _parse_date(_first_match(text, r"Сч[её]т на оплату №\s*[0-9]+\s*от\s*([^\n\r]+?)(?:\s*г\.|\n)"))
    vendor = "ООО ВОРЛД-ЛОГИСТИК" if "ВОРЛД-ЛОГИСТИК" in text else _first_match(text, r"Поставщик.*?\n([^\n\r]+)")
    contract = _extract_contract_ref(text)
    route = _extract_invoice_route(text)
    amount_rub = _parse_decimal(_first_match(text, r"Всего к оплате:\s*([\d .,]+)"))
    if amount_rub is None:
        amount_rub = _parse_decimal(_first_match(text, r"Итого:\s*([\d .,]+)"))
    vat_rate, vat_amount = _extract_invoice_vat(text)
    due_date = _parse_date(_first_match(text, r"Оплатить не позднее\s*([0-9.]+)"))
    category = EXPENSE_CATEGORY_DOMESTIC_TRANSPORT if "Москва" in route else EXPENSE_CATEGORY_BORDER_EXPEDITION
    cmr = _first_match(text, r"CMR\s*№\s*([A-Za-zА-Яа-я0-9-]+)")
    normalized = {
        "vendor": vendor,
        "document_number": number,
        "invoice_number": number,
        "document_date": invoice_date,
        "invoice_date": invoice_date,
        "contract": contract,
        "contract_ref": contract,
        "route": route,
        "CMR": cmr,
        "amount_rub": _decimal_to_float(amount_rub),
        "total_amount": _decimal_to_float(amount_rub),
        "total_amount_rub": _decimal_to_float(amount_rub),
        "currency": "RUB",
        "vat_rate": _decimal_to_float(vat_rate),
        "vat_amount_rub": _decimal_to_float(vat_amount),
        "due_date": due_date,
        "category_suggestion": category,
    }
    lines = [
        _expense_line(
            category=category,
            stage="logistics_stage",
            description=f"Счет логиста №{number or ''}: {route or 'логистический этап'}".strip(),
            amount=amount_rub,
            currency="RUB",
            amount_rub=amount_rub,
            vat_rate=vat_rate,
            vat_amount_rub=vat_amount,
            included_in_logistics_efficiency=True,
        )
    ]
    if not route:
        warnings.append("Invoice route was not recognized")
    if amount_rub is None:
        warnings.append("Invoice amount was not recognized")
    return normalized, lines, warnings


def _parse_customs_declaration(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    declaration_number = _extract_customs_declaration_number(text)
    declaration_date = _date_from_declaration_number(declaration_number) or _parse_date(_first_match(text, r"\b(\d{1,2}\.\d{1,2}\.\d{2,4})\s+\d{1,2}:\d{2}"))
    total_goods_count, total_places = _extract_customs_goods_places(text)
    gross_weight_kg, net_weight_kg, weight_item_count = _extract_customs_item_weights(text)
    invoice_currency, invoice_amount_cny, customs_rate = _extract_customs_invoice_currency(text)
    total_customs_value_rub = _parse_decimal(_first_match(text, r"\bCN\s+([\d .,]+)"))
    customs_fee = _parse_decimal(_first_match(text, r"\b1010-([\d .,]+)-643"))
    import_duty = _parse_decimal(_first_match(text, r"\b2010-([\d .,]+)-643"))
    import_vat = _parse_decimal(_first_match(text, r"\b5010-([\d .,]+)-643"))
    total_payments = _extract_customs_total_payments(text, customs_fee, import_duty, import_vat)
    release_status = "выпуск товаров разрешен" if "ВЫПУСК ТОВАРОВ РАЗРЕШЕН" in text.upper() else ""
    linked_references = _extract_customs_linked_references(text)
    goods_items = _extract_customs_goods_items(text)
    normalized = {
        "vendor": "",
        "document_number": declaration_number,
        "declaration_number": declaration_number,
        "document_date": declaration_date,
        "declaration_date": declaration_date,
        "total_goods_count": total_goods_count,
        "total_places": total_places,
        "customs_gross_weight_kg": _decimal_to_float(gross_weight_kg),
        "customs_net_weight_kg": _decimal_to_float(net_weight_kg),
        "gross_weight_kg": _decimal_to_float(gross_weight_kg),
        "net_weight_kg": _decimal_to_float(net_weight_kg),
        "customs_weight_item_count": weight_item_count,
        "invoice_currency": invoice_currency,
        "invoice_amount_cny": _decimal_to_float(invoice_amount_cny),
        "customs_currency_rate_cny": _decimal_to_float(customs_rate),
        "total_customs_value_rub": _decimal_to_float(total_customs_value_rub),
        "customs_fee_1010_rub": _decimal_to_float(customs_fee),
        "import_duty_2010_rub": _decimal_to_float(import_duty),
        "import_vat_5010_rub": _decimal_to_float(import_vat),
        "total_customs_payments_rub": _decimal_to_float(total_payments),
        "release_status": release_status,
        "linked_references": linked_references,
        "goods_items": goods_items,
        "goods_item_count": len(goods_items),
        "goods_items_parser_version": "supplier_customs_goods_items_v2",
        "currency": "RUB",
        "total_amount": _decimal_to_float(total_payments),
        "total_amount_rub": _decimal_to_float(total_payments),
    }
    lines = [
        _expense_line(
            category=EXPENSE_CATEGORY_CUSTOMS_FEE_1010,
            stage="customs_clearance",
            description="Таможенный сбор 1010 по ДТ",
            amount=customs_fee,
            currency="RUB",
            amount_rub=customs_fee,
            included_in_customs_total=True,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_IMPORT_DUTY_2010,
            stage="customs_clearance",
            description="Ввозная пошлина 2010 по ДТ",
            amount=import_duty,
            currency="RUB",
            amount_rub=import_duty,
            included_in_customs_total=True,
        ),
        _expense_line(
            category=EXPENSE_CATEGORY_IMPORT_VAT_5010,
            stage="customs_clearance",
            description="Импортный НДС 5010 по ДТ",
            amount=import_vat,
            currency="RUB",
            amount_rub=import_vat,
            vat_rate=Decimal("22"),
            vat_amount_rub=import_vat,
            included_in_customs_total=True,
        ),
    ]
    if not declaration_number:
        warnings.append("Customs declaration number was not recognized")
    if total_payments is None:
        warnings.append("Total customs payments were not recognized")
    if total_goods_count and weight_item_count and weight_item_count != total_goods_count:
        warnings.append(f"Customs declaration item weight count {weight_item_count} does not match goods count {total_goods_count}")
    if total_goods_count and not weight_item_count:
        warnings.append("Customs declaration item gross/net weights were not recognized")
    if total_goods_count and not goods_items:
        warnings.append("Customs declaration product positions were not recognized")
    elif total_goods_count and len(goods_items) != total_goods_count:
        warnings.append(
            "Customs declaration recognized product position count "
            f"{len(goods_items)} does not match declared goods count {total_goods_count}"
        )
    return normalized, lines, warnings


def _parse_bank_control_statement(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    unique_contract_number = _extract_bank_control_unique_contract_number(text)
    document_date = _parse_date(_compact_spaced_date(_first_match(
        text,
        r"Уникальный номер контракта\s+[\d\s/]+\s+от\s+(\d{1,2}\.\d{1,2}\.\s*\d\s*\d\s*\d\s*\d)",
    )))
    resident_name = _extract_bank_control_resident(text)
    non_resident = _extract_bank_control_non_resident(text)
    contract_number, contract_date, contract_currency, contract_currency_code, contract_amount, contract_amount_raw = _extract_bank_control_contract(text)
    payment_operations = _extract_bank_control_payment_operations(text)
    first_payment_operation = payment_operations[0] if payment_operations else {}
    payment_date = str(first_payment_operation.get("operation_date") or "")
    payment_amount = _parse_decimal(first_payment_operation.get("payment_amount"))
    payment_currency_code = str(first_payment_operation.get("payment_currency_code") or "")
    total_payment_operations_amount = _sum_decimal(
        operation.get("payment_amount") for operation in payment_operations if isinstance(operation, Mapping)
    )
    balance_date, calculated_balance = _extract_bank_control_balance(text)
    normalized = {
        "vendor": non_resident,
        "document_number": unique_contract_number,
        "document_date": document_date,
        "unique_contract_registration_number": unique_contract_number,
        "resident_name": resident_name,
        "non_resident_vendor": non_resident,
        "contract_number": contract_number,
        "contract_date": contract_date,
        "contract_ref": _join_parts("контракт", contract_number, f"от {contract_date}" if contract_date else ""),
        "contract_currency": contract_currency,
        "contract_currency_code": contract_currency_code,
        "contract_amount": _decimal_to_float(contract_amount),
        "contract_amount_raw": contract_amount_raw,
        "currency": contract_currency_code or contract_currency,
        "total_amount": _decimal_to_float(total_payment_operations_amount if total_payment_operations_amount is not None else contract_amount),
        "payment_operations": payment_operations,
        "payment_operations_count": len(payment_operations),
        "total_payment_operations_amount": _decimal_to_float(total_payment_operations_amount),
        "payment_operation_date": payment_date,
        "payment_operation_amount": _decimal_to_float(payment_amount),
        "payment_operation_currency_code": payment_currency_code,
        "balance_date": balance_date,
        "calculated_balance": _decimal_to_float(calculated_balance),
    }
    _append_missing_warnings(
        warnings,
        normalized,
        {
            "unique_contract_registration_number": "unique contract registration number",
            "document_date": "bank control statement date",
            "resident_name": "resident name",
            "non_resident_vendor": "non-resident/vendor",
            "contract_number": "contract number",
            "contract_date": "contract date",
            "contract_currency_code": "contract currency code",
            "payment_operations": "payment operations",
            "calculated_balance": "calculated balance",
        },
    )
    return normalized, [], warnings


def _looks_like_vtb_0401060(text: str) -> bool:
    return bool(re.search(r"\b0401060\b", text) and re.search(r"ПЛАТ[ЕЁ]ЖНОЕ\s+ПОРУЧЕНИЕ", text, re.I) and re.search(r"VTB|ВТБ", text, re.I))


def _parse_vtb_0401060_transfer(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Read the original VTB currency payment order, with no synthetic SWIFT text.

    Fail closed for incomplete/ambiguous evidence. This supported form uses a
    Russian amount-in-words currency plus currency-coded Russian bank accounts.
    """
    def one(pattern, label, flags=re.I | re.M):
        found = re.findall(pattern, text, flags)
        unique = set(found)
        if len(found) != 1 or len(unique) != 1:
            raise ValueError('VTB 0401060 missing or ambiguous ' + label)
        return found[0]
    if len(re.findall(r"\b0401060\b", text)) != 1 or len(re.findall(r"ПЛАТ[ЕЁ]ЖНОЕ\s+ПОРУЧЕНИЕ", text, re.I)) != 1:
        raise ValueError('VTB 0401060 requires exactly one original payment order')
    if not re.search(r"(?m)^\s*ИСПОЛНЕНО\s*$", text) or re.search(r"НЕ\s+ИСПОЛНЕНО|ОТМЕН[ЕЁ]Н|ОТКАЗ|ОЖИДА", text, re.I):
        raise ValueError('VTB 0401060 is not proven executed')
    if not re.search(r"китайских\s+юан", text, re.I) or re.search(r"\bRUB\b|рубл|российских\s+руб|Сумма\s+прописью[^\n]*руб", text, re.I):
        raise ValueError('VTB 0401060 requires unambiguous CNY amount in words')
    # The PDF text layer can put the date immediately before the order number.
    header = re.search(r"ПЛАТ[ЕЁ]ЖНОЕ\s+ПОРУЧЕНИЕ\s*№(.*?)(?=Сумма)", text, re.I | re.S)
    if not header:
        raise ValueError('VTB 0401060 missing payment order header')
    block = header[1]
    dates = re.findall(r"\d{2}\.\d{2}\.\d{4}", block)
    numbers = re.findall(r"\d+", re.sub(r"\d{2}\.\d{2}\.\d{4}", ' ', block))
    if len(dates) != 1 or len(numbers) != 1:
        raise ValueError('VTB 0401060 missing or ambiguous order number/date')
    date = _parse_date(dates[0])
    execution_date = _parse_date(one(r"(?m)^\s*(\d{1,2}\s+[А-Яа-я]+\s+\d{4})\s*$", 'execution date'))
    if not date or execution_date != date:
        raise ValueError('VTB 0401060 execution date differs from payment order date')
    amount = _parse_decimal(one(r"\bСумма[ \t]+([\d][\d \u00a0\u202f]*[.,]\d{2})(?!\d)", 'transfer amount'))
    if amount is None or amount <= 0:
        raise ValueError('VTB 0401060 transfer amount must be positive')
    if not re.search(r'VTB\s+BANK\s*\(PJSC\)\s+SHANGHAI\s+BRANCH', text, re.I):
        raise ValueError('VTB 0401060 missing beneficiary bank identity')
    accounts = list(dict.fromkeys(re.findall(r"\b(\d{20})\b", text)))
    debit = [a for a in accounts if a.startswith('40802') and a[5:8] == '156']
    beneficiary_accounts = [a for a in accounts if a.startswith('40807') and a[5:8] == '156']
    if len(debit) != 1 or len(beneficiary_accounts) != 1 or len(accounts) != 2:
        raise ValueError('VTB 0401060 requires unique CNY debit and beneficiary accounts')
    beneficiary = one(r"^[ \t]*([A-Z][A-Z0-9 &.,()\'/+-]*CO\.,?[ \t]*LTD)[ \t]*$", 'beneficiary', flags=re.M)
    payer = one(r"^\s*(IE\s+[^\n]+?)(?=\s{2,}Сумма|$)", 'ordering customer')
    contract_number, contract_date_raw = one(r"CONTRACT\s+([A-Z0-9/-]+)\s+DD\s+(\d{2}\.\d{2}\.\d{4})", 'contract')
    contract_date = _parse_date(contract_date_raw)
    if not contract_date:
        raise ValueError('VTB 0401060 invalid contract date')
    details = one(r"^\s*(CONTRACT[^\n]+)\s*$", 'payment details')
    normalized = {'document_number': numbers[0], 'transfer_application_number': numbers[0], 'document_date': date,
        'execution_status': 'ИСПОЛНЕНО', 'execution_time': execution_date, 'execution_date': execution_date,
        'currency': 'CNY', 'transfer_amount': _decimal_to_float(amount), 'total_amount': _decimal_to_float(amount),
        'debit_account': debit[0], 'ordering_customer': payer.strip(), 'beneficiary_customer': beneficiary.strip(),
        'beneficiary_account': beneficiary_accounts[0], 'beneficiary_bank': 'VTB BANK (PJSC) SHANGHAI BRANCH',
        'beneficiary_bank_swift_bic': one(r"\b(VTBRCNSH[A-Z0-9]{3})\b", 'beneficiary bank BIC'),
        'vendor': beneficiary.strip(), 'contract_ref': 'CONTRACT '+contract_number+' DD '+contract_date_raw,
        'contract_number': contract_number, 'contract_date': contract_date, 'payment_details': details.strip(),
        'source_document_format': 'original_vtb_0401060_executed_currency_payment_order',
        'execution_datetime_precision': 'date_only', 'bank': 'ВТБ'}
    return normalized, [], []


def _parse_bank_transfer_application(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    application_number = _first_match(text, r"на перевод\s*№\s*([A-Za-zА-Яа-я0-9/-]+)")
    document_date = _parse_date(_first_match(text, r"от\s*(?:г\.)?\s*(\d{1,2}\s+[А-Яа-яA-Za-z]+\s+\d{4})"))
    execution_status, execution_time = _extract_bank_transfer_execution(text)
    debit_account = _extract_bank_transfer_debit_account(text)
    currency = _extract_bank_transfer_currency(text)
    transfer_amount, amount_in_words = _extract_bank_transfer_amount_and_words(text)
    ordering_block = _extract_bank_transfer_field_block(text, "50", ("Банк-посредник", "Intermediary Institution", "56"))
    ordering_customer = _clean_bank_transfer_party_name(ordering_block)
    payer_address = _clean_bank_transfer_party_address(ordering_block)
    payer_country_code = _first_match(ordering_block, r"CODE\s+COUNTRY\s*:\s*([A-Z]{2})")
    payer_inn = _first_match(ordering_block, r"\bINN\s*:\s*([0-9]{8,14})")
    intermediary_bank = _extract_bank_transfer_field_block(text, "56", ("Банк получателя", "Account with Institution", "57"))
    beneficiary_bank = _extract_bank_transfer_field_block(text, "57", ("Получатель", "Account number", "59"))
    beneficiary_block = _extract_bank_transfer_field_block(text, "59", ("Назначение платежа", "Details of payment", "70"))
    beneficiary_account = _first_match(beneficiary_block, r"\b(\d{12,34})\b") or _extract_bank_transfer_beneficiary_account(text)
    beneficiary_customer = _clean_beneficiary_customer(beneficiary_block, beneficiary_account)
    beneficiary_address = _clean_bank_transfer_party_address(beneficiary_block, skip_account=beneficiary_account)
    beneficiary_country = _extract_bank_transfer_country(beneficiary_block)
    beneficiary_bank_swift_bic = _extract_bank_transfer_swift_bic(beneficiary_bank)
    beneficiary_bank_address = _extract_bank_transfer_bank_address(beneficiary_bank, swift_bic=beneficiary_bank_swift_bic)
    beneficiary_bank_country = _extract_bank_transfer_country(beneficiary_bank)
    beneficiary_bank_clearing_code = _first_match(beneficiary_bank, r"(//[A-Z]{2}[0-9A-Z]+)")
    payment_details = _extract_bank_transfer_payment_details(text)
    contract_ref = _extract_bank_transfer_contract_ref(payment_details, text)
    if contract_ref and (not payment_details or "CONTRACT" not in payment_details.upper()):
        payment_details = contract_ref
    contract_number, contract_date = _extract_bank_transfer_contract_parts(contract_ref or payment_details)
    charges_mode = _extract_bank_transfer_charges_mode(text)
    sender_to_receiver_info = _extract_bank_transfer_optional_block(text, "72", ("77B", "Расходы и комиссии"))
    regulatory_reporting = _extract_bank_transfer_optional_block(text, "77B", ("Расходы и комиссии",))
    normalized = {
        "vendor": beneficiary_customer,
        "document_number": application_number,
        "document_date": document_date,
        "transfer_application_number": application_number,
        "execution_status": execution_status,
        "execution_time": execution_time,
        "debit_account": debit_account,
        "currency": currency,
        "transfer_amount": _decimal_to_float(transfer_amount),
        "total_amount": _decimal_to_float(transfer_amount),
        "amount_in_words": amount_in_words,
        "ordering_customer": ordering_customer,
        "payer_address": payer_address,
        "payer_inn": payer_inn,
        "payer_country_code": payer_country_code,
        "payer_country": payer_country_code,
        "intermediary_bank": _clean_bank_transfer_block_value(intermediary_bank),
        "beneficiary_customer": beneficiary_customer,
        "beneficiary_address": beneficiary_address,
        "beneficiary_country": beneficiary_country,
        "beneficiary_account": beneficiary_account,
        "beneficiary_bank": _clean_bank_transfer_block_value(beneficiary_bank),
        "beneficiary_bank_swift_bic": beneficiary_bank_swift_bic,
        "beneficiary_bank_address": beneficiary_bank_address,
        "beneficiary_bank_country": beneficiary_bank_country,
        "beneficiary_bank_clearing_code": beneficiary_bank_clearing_code,
        "payment_details": payment_details,
        "contract_ref": contract_ref,
        "contract_number": contract_number,
        "contract_date": contract_date,
        "charges_mode": charges_mode,
        "sender_to_receiver_info": sender_to_receiver_info,
        "regulatory_reporting": regulatory_reporting,
    }
    _append_missing_warnings(
        warnings,
        normalized,
        {
            "transfer_application_number": "transfer application number",
            "document_date": "transfer application date",
            "execution_status": "execution status",
            "debit_account": "debit account",
            "currency": "currency",
            "transfer_amount": "transfer amount",
            "ordering_customer": "ordering customer",
            "beneficiary_customer": "beneficiary/customer",
            "beneficiary_account": "beneficiary account",
            "beneficiary_bank": "beneficiary bank",
            "payment_details": "payment details",
            "contract_number": "contract number",
            "contract_date": "contract date",
            "charges_mode": "charges mode",
        },
    )
    return normalized, [], warnings


def _looks_like_bank_fee_statement(haystack: str) -> bool:
    return bool(
        ("втб" in haystack or "vtb" in haystack)
        and re.search(
            r"(?im)^\s*(?:выписка(?:\s+за\s+период|\s+по\s+сч[её]ту)?|bank\s+statement)\b",
            haystack,
        )
        and (
            re.search(r"(?:\d[\s-]?){20}", haystack)
            or re.search(r"\baccount\s*(?:no\.?|number)?\s*[:№]?", haystack)
        )
        and (
            re.search(
                r"(?:за\s+период|period)[^\n]{0,80}\d{1,2}[./]\d{1,2}[./]\d{4}",
                haystack,
            )
            or (
                "opening balance" in haystack
                and "closing balance" in haystack
            )
        )
    )


def _parse_vtb_bank_fee_statement(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    account_sections: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for section_index, section_text in enumerate(
        _split_vtb_account_sections(text), start=1
    ):
        section_period_start, section_period_end = _extract_statement_period(
            section_text
        )
        section_accounts = _extract_statement_accounts(section_text)
        section_account = _extract_statement_account_number(
            section_text, section_accounts
        )
        section_currency = _extract_statement_account_currency(
            section_text, account_number=section_account
        )
        section_id = "stmtsec_" + hashlib.sha256(
            "|".join(
                [
                    section_account,
                    section_currency,
                    section_period_start,
                    section_period_end,
                ]
            ).encode("utf-8")
        ).hexdigest()[:20]
        section_rows = _extract_vtb_statement_rows(
            section_text,
            account_currency=section_currency,
            account_number=section_account,
            section_id=section_id,
        )
        section_review_required = bool(
            not section_account
            or not section_currency
            or not section_period_start
            or not section_period_end
        )
        if section_review_required:
            section_rows = [
                {**item, "section_review_required": True}
                for item in section_rows
            ]
        rows.extend(section_rows)
        account_sections.append(
            {
                "section_id": section_id,
                "section_index": section_index,
                "account_number": section_account,
                "account_currency": section_currency,
                "period_start": section_period_start,
                "period_end": section_period_end,
                "opening_balance": _decimal_to_storage(
                    _extract_statement_balance(
                        section_text, ("Входящий остаток", "Opening balance")
                    )
                ),
                "closing_balance": _decimal_to_storage(
                    _extract_statement_balance(
                        section_text, ("Исходящий остаток", "Closing balance")
                    )
                ),
                "operations": section_rows,
                "review_required": section_review_required,
            }
        )
    period_start = min(
        (
            str(item.get("period_start") or "")
            for item in account_sections
            if str(item.get("period_start") or "")
        ),
        default="",
    )
    period_end = max(
        (
            str(item.get("period_end") or "")
            for item in account_sections
            if str(item.get("period_end") or "")
        ),
        default="",
    )
    accounts = _extract_statement_accounts(text)
    account_number = (
        str(account_sections[0].get("account_number") or "")
        if len(account_sections) == 1
        else ""
    )
    account_currency = (
        str(account_sections[0].get("account_currency") or "")
        if len(account_sections) == 1
        else "MIXED"
    )
    normalized = {
        "document_type": FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
        "vendor": "ВТБ",
        "bank": "ВТБ",
        "statement_number": _first_match(text[:1000], r"(?:Выписка|Statement)\s*№\s*([A-Za-zА-Яа-я0-9/-]+)", flags=re.I),
        "period_start": period_start,
        "period_end": period_end,
        "statement_period_start": period_start,
        "statement_period_end": period_end,
        "account_number": account_number,
        "account_currency": account_currency,
        "accounts": accounts,
        "account_sections": account_sections,
        "opening_balance": (
            account_sections[0].get("opening_balance")
            if len(account_sections) == 1
            else None
        ),
        "closing_balance": (
            account_sections[0].get("closing_balance")
            if len(account_sections) == 1
            else None
        ),
        "operations": rows,
        "fee_rows": [row for row in rows if row.get("row_type") == "bank_fee"],
        "payment_rows": [row for row in rows if row.get("row_type") == "supplier_payment"],
        "conversion_rows": [row for row in rows if row.get("row_type") == "conversion_in"],
    }
    _append_missing_warnings(
        warnings,
        normalized,
        {
            "period_start": "statement period start",
            "period_end": "statement period end",
            "account_number": "statement account number",
            "account_currency": "statement account currency",
        },
    )
    if not normalized["fee_rows"]:
        warnings.append("VTB statement parser found no bank fee rows")
    if any(bool(item.get("review_required")) for item in account_sections):
        warnings.append(
            "One or more VTB statement sections need account/currency/period review"
        )
    return normalized, [], warnings


def _split_vtb_account_sections(text: str) -> list[str]:
    matches = list(
        re.finditer(
            r"(?im)^[ \t\f]*ВЫПИСКА\s+за\s+период[^\n]*\r?\n"
            r"[ \t\f]*Сч[её]т\s+(?:\d[\s-]?){20}",
            text,
        )
    )
    if not matches:
        return [text]
    sections: list[str] = []
    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append(text[start:end])
    return sections


def bank_fee_statement_import_is_complete(
    document: Mapping[str, Any],
) -> bool:
    """Return true only for a fully confirmed exact-order fee projection.

    ``confirmed_partial_or_complete`` is retained as a read-compatible legacy
    status. Its exact atomic/group evidence decides whether the import is
    complete. A literal legacy ``confirmed`` remains accepted when older
    payloads do not carry the newer row projection, but explicit blockers
    always win.
    """

    normalized = dict(document.get("normalized_parse") or {})
    statement_import = dict(normalized.get("statement_import") or {})
    import_status = str(statement_import.get("import_status") or "").strip()
    if import_status not in {
        BANK_FEE_IMPORT_STATUS_CONFIRMED,
        BANK_FEE_IMPORT_STATUS_LEGACY_PARTIAL_OR_COMPLETE,
    }:
        return False
    return _bank_fee_statement_import_evidence_complete(
        document,
        allow_empty_legacy_confirmation=(
            import_status == BANK_FEE_IMPORT_STATUS_CONFIRMED
        ),
    )


def _bank_fee_statement_import_evidence_complete(
    document: Mapping[str, Any],
    *,
    allow_empty_legacy_confirmation: bool,
) -> bool:
    normalized = dict(document.get("normalized_parse") or {})
    statement_import = dict(normalized.get("statement_import") or {})
    parse_status = str(
        document.get("parse_status")
        or normalized.get("parse_status")
        or ""
    ).strip()
    if parse_status not in {
        FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
        FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED,
    }:
        return False

    for error_value in (
        document.get("errors"),
        normalized.get("errors"),
        statement_import.get("errors"),
    ):
        if _string_list(error_value):
            return False

    status_evidence = (
        document.get("order_match_status"),
        normalized.get("order_match_status"),
        statement_import.get("order_match_status"),
        document.get("payment_operation_match_status"),
        normalized.get("payment_operation_match_status"),
        statement_import.get("payment_operation_match_status"),
        statement_import.get("status"),
        statement_import.get("match_confidence"),
    )
    if any(
        str(value or "").strip() in BANK_FEE_IMPORT_BLOCKING_STATES
        for value in status_evidence
    ):
        return False

    matched_rows = [
        dict(item)
        for item in statement_import.get("matched_fee_rows") or []
        if isinstance(item, Mapping)
        and str(item.get("confidence") or "") != BANK_FEE_CONFIDENCE_WEAK
    ]
    logical_groups = [
        dict(item)
        for item in statement_import.get("logical_fee_groups") or []
        if isinstance(item, Mapping)
    ]
    if not matched_rows and not logical_groups:
        return allow_empty_legacy_confirmation

    for item in [*matched_rows, *logical_groups]:
        operation_status = str(item.get("operation_status") or "").strip()
        if operation_status not in BANK_FEE_IMPORT_COMPLETE_OPERATION_STATES:
            return False

    confirmed_operation_ids = {
        str(value)
        for value in statement_import.get("confirmed_operation_ids") or []
        if str(value)
    }
    projected_operation_ids = {
        str(item.get("semantic_operation_id") or "")
        for item in matched_rows
        if str(item.get("semantic_operation_id") or "")
    }
    if (
        confirmed_operation_ids
        and projected_operation_ids
        and not projected_operation_ids.issubset(confirmed_operation_ids)
    ):
        return False
    return True


def build_bank_fee_statement_import_preview(
    statement: Mapping[str, Any],
    *,
    shipment: Mapping[str, Any],
    payment_documents: list[Mapping[str, Any]],
    existing_operation_ids: set[str] | None = None,
    existing_operation_index: Mapping[str, set[str]] | None = None,
    target_shipment_id: str = "", anchor_choices: Mapping[str, Any] | None = None,
    existing_anchors: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    existing_anchors = existing_anchors or {}
    owner_by_anchor = {d["document_id"]: d.get("invoice_owners", []) for d in payment_documents if d.get("document_id")}
    anchors = [_payment_anchor_from_document(document) for document in payment_documents]
    anchors = [anchor for anchor in anchors if anchor.get("amount_cny") is not None or anchor.get("operation_number")]
    statement_rows = [dict(item) for item in statement.get("operations") or []]
    fee_rows = [dict(item) for item in statement.get("fee_rows") or []]
    matched_fee_rows: list[dict[str, Any]] = []
    ignored_rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    anchor_payloads: list[dict[str, Any]] = []
    for anchor in anchors:
        anchor_payload = _match_statement_anchor(anchor, statement_rows, shipment=shipment)
        anchor_payloads.append(anchor_payload)
        for row in fee_rows:
            match = _match_fee_row_to_anchor(row, anchor, anchor_payload, shipment=shipment)
            if match["confidence"] in BANK_FEE_IMPORTABLE_CONFIDENCES:
                matched_fee_rows.append({**row, **match})
    by_fee = defaultdict(list)
    for candidate in matched_fee_rows:
        by_fee[candidate["semantic_operation_id"]].append(candidate)
    matched_fee_rows = []
    for fee_id, candidates in by_fee.items():
        def strength(candidate):
            reasons = candidate.get("match_reasons") or []
            return (int("fee row references same operation number" in reasons),
                    int("fee purpose contains same CNY payment amount" in reasons),
                    int(candidate.get("confidence") == BANK_FEE_CONFIDENCE_STRONG))
        strongest = max(map(strength, candidates))
        candidates = sorted((c for c in candidates if strength(c) == strongest), key=lambda c:c["matched_anchor_document_id"])
        candidates_by_id = {c["matched_anchor_document_id"]:c for c in candidates}
        eligible = [c for c in candidates_by_id.values() if not target_shipment_id or target_shipment_id in owner_by_anchor.get(c["matched_anchor_document_id"], [])]
        if not eligible:
            continue
        row = eligible[0]
        saved_anchor = existing_anchors.get(fee_id)
        if saved_anchor and saved_anchor in {c["matched_anchor_document_id"] for c in eligible}:
            row = candidates_by_id[saved_anchor]
        elif len(candidates_by_id) > 1:
            choices = (anchor_choices or {}).get(fee_id) or {}
            chosen = choices.get("document_id")
            reason = str(choices.get("reason") or "").strip()
            if chosen:
                if not reason or chosen not in {c["matched_anchor_document_id"] for c in eligible}:
                    raise ValueError("Выберите подходящий платёж и укажите основание по выписке.")
                row = {**candidates_by_id[chosen], "operator_anchor_reason": reason}
            else:
                row = {**row, "ambiguous_anchors": [{"document_id":c["matched_anchor_document_id"],
                        "number":c["matched_anchor_operation_number"], "amount_cny":c.get("matched_anchor_amount_cny"),
                        "selectable":c in eligible} for c in candidates_by_id.values()]}
        matched_fee_rows.append(row)
    matched_ids = {str(item.get("row_id") or "") for item in matched_fee_rows}
    for row in statement_rows:
        row_id = str(row.get("row_id") or "")
        if row_id and row_id in matched_ids:
            continue
        ignored_rows.append(_statement_row_preview(row, reason=_ignored_statement_row_reason(row, anchors)))
    matched_fee_rows = _dedupe_statement_rows(matched_fee_rows)
    matched_fee_rows, logical_fee_groups = _logical_bank_fee_groups(
        matched_fee_rows
    )
    existing_ids = set(existing_operation_ids or set())
    existing_by_reference = {
        str(key): {str(value) for value in values}
        for key, values in dict(existing_operation_index or {}).items()
    }
    matched_fee_rows = [
        _statement_preview_import_state(
            row,
            already_imported=str(row.get("semantic_operation_id") or "")
            in existing_ids,
            conflict=bool(
                existing_by_reference.get(_statement_reference_identity(row), set())
                - {str(row.get("semantic_operation_id") or "")}
            ) or (row["semantic_operation_id"] in existing_anchors and
                  row.get("matched_anchor_document_id") != existing_anchors[row["semantic_operation_id"]]),
            ambiguous=bool(row.get("section_review_required") or row.get("ambiguous_anchors")),
        )
        for row in matched_fee_rows
    ]
    if not anchors:
        warnings.append("В заказе нет CNY payment anchor: загрузите заявление на перевод перед импортом выписки")
    weak_candidates = [
        {**row, **_best_weak_fee_match(row, anchors, shipment=shipment)}
        for row in fee_rows
        if str(row.get("row_id") or "") not in matched_ids
    ]
    weak_candidates = [
        row for row in weak_candidates if row.get("confidence") == BANK_FEE_CONFIDENCE_WEAK
    ]
    if weak_candidates:
        warnings.append("Есть fee rows со слабым совпадением; автоматический импорт не выполняется для weak match")
    status = (
        "ready_to_confirm"
        if any(
            item.get("operation_status") == "new"
            for item in matched_fee_rows
        )
        else "needs_review"
    )
    if not matched_fee_rows:
        warnings.append("Комиссии, привязанные к payment anchor заказа, не найдены")
    if any(item.get("operation_status") == "needs_review" for item in matched_fee_rows):
        warnings.append(
            "Часть строк не имеет полного section context и вынесена в блок разбора"
        )
    totals = _fee_totals_by_currency(matched_fee_rows)
    confidence_order = {BANK_FEE_CONFIDENCE_STRONG: 3, BANK_FEE_CONFIDENCE_PROBABLE: 2, BANK_FEE_CONFIDENCE_WEAK: 1}
    best_confidence = ""
    for row in matched_fee_rows:
        confidence = str(row.get("confidence") or "")
        if confidence_order.get(confidence, 0) > confidence_order.get(best_confidence, 0):
            best_confidence = confidence
    return {
        "status": status,
        "logical_grouping_version": BANK_FEE_LOGICAL_GROUPING_VERSION,
        "payment_anchors": anchor_payloads,
        "matched_fee_rows": matched_fee_rows,
        "logical_fee_groups": _logical_fee_group_states(
            logical_fee_groups,
            matched_fee_rows,
        ),
        "ignored_rows": ignored_rows,
        "weak_candidates": weak_candidates,
        "fee_totals_by_currency": totals,
        "match_confidence": best_confidence or "",
        "match_reasons": _dedupe_strings(
            reason
            for row in matched_fee_rows
            for reason in _string_list(row.get("match_reasons"))
        ),
        "warnings": _dedupe_strings(warnings),
        "ignored_row_count": len(ignored_rows),
    }


def _statement_preview_import_state(
    row: Mapping[str, Any],
    *,
    already_imported: bool,
    conflict: bool,
    ambiguous: bool,
) -> dict[str, Any]:
    if conflict:
        status = "conflict"
    elif already_imported:
        status = "already_imported"
    elif ambiguous:
        status = "needs_review"
    else:
        status = "new"
    return {
        **dict(row),
        "operation_status": status,
        "already_imported": already_imported,
        "selected_by_default": False,
        "import_allowed": status == "new",
        "review_warning": (
            "Та же банковская reference identity уже импортирована с другими semantic данными."
            if conflict
            else "Страница/секция не имеет полного доказанного account/currency/period context; нужен явный выбор оператора."
            if ambiguous and bool(row.get("section_review_required"))
            else
            "Несколько строк имеют одинаковую связь с платежом; нужен явный выбор оператора."
            if ambiguous
            else ""
        ),
    }


def _logical_bank_fee_reference(row: Mapping[str, Any]) -> str:
    explicit = str(row.get("mt103_ref") or "").strip()
    if explicit:
        return re.sub(r"\s+", "", explicit).casefold()
    purpose = str(row.get("payment_purpose") or "")
    match = re.search(
        r"(?:reference|ref\.?|реф(?:еренс)?|ссылк[аи])\s*[:№#-]?\s*(\d{4,})",
        purpose,
        flags=re.I,
    )
    if match:
        return str(match.group(1))
    # VTB splits one tariff charge into multiple debits while preserving the
    # bank document/reference number (26GN527 uses 244189 on two dates).
    return str(row.get("bank_document_number") or "").strip()


def _bank_fee_vat_semantics(row: Mapping[str, Any]) -> str:
    purpose = str(row.get("payment_purpose") or "").casefold()
    if str(row.get("fee_category") or "") == EXPENSE_CATEGORY_CURRENCY_CONTROL_VAT:
        return "separate_vat_component"
    if "включая ндс" in purpose:
        return "vat_included"
    if re.search(r"ндс\s+не\s+облага", purpose):
        return "vat_not_applicable"
    return "not_stated"


def _logical_bank_fee_groups(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    grouped: defaultdict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        reference = _logical_bank_fee_reference(row)
        semantic_id = str(row.get("semantic_operation_id") or "")
        anchor_document_id = str(
            row.get("matched_anchor_document_id") or ""
        )
        anchor_operation_number = str(
            row.get("matched_anchor_operation_number") or ""
        )
        currency = str(row.get("currency") or "").upper()
        if anchor_document_id or anchor_operation_number:
            # A payment is the operator's atomic selection boundary.  VTB may
            # debit that payment through several tariff categories and bank
            # document numbers (for example VK + SWIFT); selecting only one
            # would leave the payment's bank cost partially assigned.
            key = (
                "payment_anchor",
                anchor_document_id,
                anchor_operation_number,
                currency,
            )
        elif reference:
            key = (
                "reference",
                str(row.get("fee_category") or ""),
                currency,
                reference,
            )
        else:
            # Two rows of one category are not duplicates merely because their
            # category matches.  Without a common reference they stay distinct
            # logical commissions.
            key = ("atomic", semantic_id)
        grouped[key].append(dict(row))
    annotated: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    for key, atomic_rows in sorted(grouped.items(), key=lambda item: item[0]):
        logical_id = "bankfee_" + hashlib.sha256(
            "|".join(key).encode("utf-8")
        ).hexdigest()
        dates = sorted(
            str(item.get("operation_date") or "")
            for item in atomic_rows
            if str(item.get("operation_date") or "")
        )
        currency = str(atomic_rows[0].get("currency") or "").upper()
        amount = sum(
            (
                _parse_decimal(
                    item.get("amount")
                    or item.get("debit_cny")
                    or item.get("debit_rub")
                )
                or Decimal("0")
                for item in atomic_rows
            ),
            Decimal("0"),
        )
        vat_semantics = sorted(
            {_bank_fee_vat_semantics(item) for item in atomic_rows}
        )
        fee_categories = sorted(
            {
                str(item.get("fee_category") or "")
                for item in atomic_rows
                if str(item.get("fee_category") or "")
            }
        )
        references = sorted(
            {
                _logical_bank_fee_reference(item)
                for item in atomic_rows
                if _logical_bank_fee_reference(item)
            }
        )
        group = {
            "logical_fee_id": logical_id,
            "matched_anchor_document_id": str(
                atomic_rows[0].get("matched_anchor_document_id") or ""
            ),
            "matched_anchor_operation_number": str(
                atomic_rows[0].get("matched_anchor_operation_number") or ""
            ),
            "fee_category": (
                fee_categories[0]
                if len(fee_categories) == 1
                else "bank_fee_group"
            ),
            "fee_categories": fee_categories,
            "currency": currency,
            "amount": _decimal_to_storage(amount),
            "date_from": dates[0] if dates else "",
            "date_to": dates[-1] if dates else "",
            "reference": references[0] if len(references) == 1 else "",
            "references": references,
            "vat_semantics": vat_semantics,
            "atomic_count": len(atomic_rows),
            "atomic_operation_ids": [
                str(item.get("semantic_operation_id") or "")
                for item in atomic_rows
            ],
            "atomic_rows": atomic_rows,
        }
        groups.append(group)
        annotated.extend(
            {
                **item,
                "logical_fee_id": logical_id,
                "logical_fee_atomic_count": len(atomic_rows),
                "logical_fee_amount": group["amount"],
                "logical_fee_reference": group["reference"],
                "vat_semantics": _bank_fee_vat_semantics(item),
            }
            for item in atomic_rows
        )
    annotated.sort(
        key=lambda item: (
            str(item.get("operation_date") or ""),
            str(item.get("semantic_operation_id") or ""),
        )
    )
    return annotated, groups


def _logical_fee_group_states(
    groups: list[dict[str, Any]],
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    row_by_operation = {
        str(item.get("semantic_operation_id") or ""): dict(item)
        for item in rows
        if str(item.get("semantic_operation_id") or "")
    }
    status_by_operation = {
        operation_id: str(item.get("operation_status") or "")
        for operation_id, item in row_by_operation.items()
    }
    result = []
    for group in groups:
        statuses = {
            status_by_operation.get(operation_id, "needs_review")
            for operation_id in group["atomic_operation_ids"]
        }
        status = (
            "new"
            if statuses in ({"new"}, {"new", "already_imported"}, {"new", "confirmed"})
            else "already_imported"
            if statuses == {"already_imported"}
            else "conflict"
            if "conflict" in statuses
            else "needs_review"
        )
        result.append(
            {
                **group,
                "atomic_rows": [
                    row_by_operation.get(operation_id, {})
                    for operation_id in group["atomic_operation_ids"]
                ],
                "operation_status": status,
                "import_allowed": status == "new",
                "selected_by_default": False,
            }
        )
    return result


def _statement_reference_identity(row: Mapping[str, Any]) -> str:
    material = [
        re.sub(r"\D+", "", str(row.get("account_number") or "")),
        str(row.get("account_currency") or row.get("currency") or "").upper(),
        str(row.get("operation_date") or ""),
        str(row.get("bank_document_number") or row.get("document_number") or ""),
        str(row.get("operation_number") or ""),
        str(row.get("fee_category") or ""),
    ]
    if not any(material[2:5]):
        return ""
    return "bankref_" + hashlib.sha256(
        "|".join(material).encode("utf-8")
    ).hexdigest()


def _extract_statement_period(text: str) -> tuple[str, str]:
    patterns = (
        r"(?:за\s+период|период)\s*(?:с\s*)?(\d{1,2}\.\d{1,2}\.\d{4})\s*(?:-|–|—|по)\s*(\d{1,2}\.\d{1,2}\.\d{4})",
        r"(\d{1,2}\.\d{1,2}\.\d{4})\s*(?:-|–|—)\s*(\d{1,2}\.\d{1,2}\.\d{4})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I)
        if match:
            return _parse_date(match.group(1)), _parse_date(match.group(2))
    return "", ""


def _extract_statement_accounts(text: str) -> list[str]:
    seen: set[str] = set()
    accounts: list[str] = []
    for match in re.finditer(r"(?:\d[\s-]?){20}", text):
        account = re.sub(r"\D+", "", match.group(0))
        if len(account) == 20 and account not in seen:
            seen.add(account)
            accounts.append(account)
    return accounts


def _extract_statement_account_number(text: str, accounts: list[str]) -> str:
    labeled = _first_match(
        text,
        r"(?:Счет|Сч[её]т|Account)[^\d]{0,80}((?:\d[\s-]?){20})",
        flags=re.I,
    )
    if labeled:
        normalized = re.sub(r"\D+", "", labeled)
        if len(normalized) == 20:
            return normalized
    return accounts[0] if accounts else ""


def _extract_statement_account_currency(text: str, *, account_number: str) -> str:
    window = _window_around(text, account_number, radius=300) if account_number else text[:1200]
    header_window = (
        text[
            max(0, text.find(account_number) - 40) : text.find(account_number)
            + len(account_number)
            + 160
        ]
        if account_number and text.find(account_number) >= 0
        else window[:240]
    )
    header_currency = _first_match(
        header_window,
        r"Валюта\s+(156|643|CNY|CNH|RMB|RUB|RUR|ЮАН|РУБ)",
        flags=re.I,
    )
    if header_currency:
        return _normalize_statement_currency(header_currency)
    if re.search(r"Китайск(?:ий|ого)\s+юан", header_window, flags=re.I):
        return "CNY"
    if re.search(r"Российск(?:ий|ого)\s+руб", header_window, flags=re.I):
        return "RUB"
    explicit = _first_match(
        window,
        r"(?:Валюта\s+(?:сч[её]та|account)|Account\s+currency)[^\n\rA-ZА-Яа-я]{0,40}(RUB|CNY|CNH|RMB|РУБ|ЮАН)",
        flags=re.I,
    )
    if explicit:
        return _normalize_statement_currency(explicit)
    if account_number.startswith("408021") or re.search(r"\bCNY\b|ЮАН", window, flags=re.I):
        return "CNY"
    if account_number.startswith("408028") or re.search(r"\bRUB\b|РУБ", window, flags=re.I):
        return "RUB"
    return ""


def _normalize_statement_currency(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text in {"156", "CNY", "CNH", "RMB", "ЮАН"}:
        return "CNY"
    if text in {"643", "RUB", "RUR", "РУБ"}:
        return "RUB"
    return text


def _extract_statement_balance(text: str, labels: tuple[str, ...]) -> Decimal | None:
    for label in labels:
        match = re.search(rf"{re.escape(label)}[^\d\-]{{0,80}}([0-9][\d\s\u00a0\u202f.,]*[,.]\d{{2}})", text, flags=re.I)
        value = _parse_decimal(match.group(1) if match else "")
        if value is not None:
            return value
    return None


def _extract_vtb_statement_rows(
    text: str,
    *,
    account_currency: str,
    account_number: str = "",
    section_id: str = "",
) -> list[dict[str, Any]]:
    lines = _text_to_lines(text)
    candidates: list[tuple[int, str]] = []
    current_index = -1
    current_lines: list[str] = []

    def flush_current() -> None:
        if current_index < 0 or not current_lines:
            return
        segment = " ".join(current_lines)
        lower = segment.casefold()
        if any(token in lower for token in ("комис", "ндс", "swift", "mt103", "adv pmt", "advance payment", "вк", "валютн", "операц", "платеж", "платёж", "перевод", "зачислен", "покупк", "конверс")):
            candidates.append((current_index, segment))

    for index, line in enumerate(lines):
        if _looks_like_statement_row_start(line):
            flush_current()
            current_index = index
            current_lines = [line]
        elif current_lines:
            current_lines.append(line)
    flush_current()
    if not candidates:
        for index, line in enumerate(lines):
            lower = line.casefold()
            if not re.search(r"\d", line):
                continue
            if any(token in lower for token in ("комис", "ндс", "swift", "mt103", "adv pmt", "advance payment", "вк", "валютн", "операц", "платеж", "платёж", "перевод", "зачислен", "покупк", "конверс")):
                candidates.append((index, line))
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, segment in candidates:
        row = _statement_row_from_segment(
            segment,
            index=index,
            account_currency=account_currency,
            account_number=account_number,
            section_id=section_id,
        )
        if not row:
            continue
        row_id = str(row.get("row_id") or "")
        if row_id in seen:
            continue
        seen.add(row_id)
        rows.append(row)
    rows.sort(key=lambda item: (str(item.get("operation_date") or ""), str(item.get("operation_number") or ""), str(item.get("row_id") or "")))
    return rows


def _statement_row_from_segment(
    segment: str,
    *,
    index: int,
    account_currency: str,
    account_number: str = "",
    section_id: str = "",
) -> dict[str, Any]:
    purpose = _normalized_statement_business_segment(segment)
    operation_date = _parse_date(_first_match(segment, r"(\d{1,2}\.\d{1,2}\.\d{4})"))
    document_number = (
        _first_match(segment, r"(?:Плат[её]жное\s+поручение|Поручение|Док(?:умент)?\.?)\s*№\s*([A-Za-zА-Яа-я0-9/-]+)", flags=re.I)
        or _first_match(segment, r"^\d{1,2}\.\d{1,2}\.\d{2,4}\s+([A-Za-zА-Яа-я0-9/-]+)\s+\S+\s+\d{8,14}\s+\d{9}\s+(?:\d[\s-]?){20}", flags=re.I)
        or _first_match(
            segment,
            r"^\d{1,2}\.\d{1,2}\.\d{2,4}\s+(\S+)\s+\d{2}\b",
            flags=re.I,
        )
        or ""
    )
    operation_number = _extract_statement_operation_number(segment)
    category = _statement_fee_category(segment)
    row_type = "bank_fee" if category else _statement_non_fee_row_type(segment)
    if not operation_number and row_type == "supplier_payment":
        operation_number = _digits_only(document_number)
    amount_currency = _statement_amount_currency(segment, account_currency=account_currency, row_type=row_type)
    debit_cny = amount_currency[0] if amount_currency[1] == "CNY" and row_type in {"bank_fee", "supplier_payment"} else None
    debit_rub = amount_currency[0] if amount_currency[1] == "RUB" and row_type in {"bank_fee", "supplier_payment"} else None
    credit_cny = amount_currency[0] if amount_currency[1] == "CNY" and row_type == "conversion_in" else None
    credit_rub = amount_currency[0] if amount_currency[1] == "RUB" and row_type == "conversion_in" else None
    amount_in_purpose = _statement_amount_in_purpose(segment)
    semantic_seed = "|".join(
        [
            re.sub(r"\D+", "", account_number),
            account_currency,
            operation_date,
            document_number,
            operation_number,
            row_type,
            category,
            _decimal_to_storage(amount_currency[0]),
            re.sub(r"\s+", " ", purpose).strip().casefold(),
        ]
    )
    semantic_operation_id = "bankop_" + hashlib.sha256(
        semantic_seed.encode("utf-8")
    ).hexdigest()
    return {
        "row_id": "stmtrow_" + semantic_operation_id.split("_", 1)[1][:20],
        "semantic_operation_id": semantic_operation_id,
        "section_id": section_id,
        "account_number": account_number,
        "account_currency": account_currency,
        "source_line_index": index,
        "row_type": row_type,
        "operation_date": operation_date,
        "operation_datetime": "",
        "bank_document_number": document_number,
        "operation_number": operation_number,
        "operation_code": _first_match(segment, r"\bВО\s*([0-9]{3,6})\b", flags=re.I),
        "counterparty": _extract_statement_counterparty(segment),
        "counterparty_account": _extract_statement_counterparty_account(segment),
        "debit_cny": _decimal_to_storage(debit_cny) if debit_cny is not None else None,
        "credit_cny": _decimal_to_storage(credit_cny) if credit_cny is not None else None,
        "debit_rub": _decimal_to_storage(debit_rub) if debit_rub is not None else None,
        "credit_rub": _decimal_to_storage(credit_rub) if credit_rub is not None else None,
        "amount": _decimal_to_storage(amount_currency[0]) if amount_currency[0] is not None else "",
        "currency": amount_currency[1],
        "amount_in_purpose_cny": _decimal_to_storage(amount_in_purpose),
        "payment_purpose": purpose,
        "mt103_ref": _extract_statement_mt103(segment),
        "contract_number": _extract_statement_contract_number(segment),
        "contract_date": _extract_statement_contract_date(segment),
        "invoice_number": _extract_statement_invoice_number(segment),
        "invoice_date": _extract_statement_invoice_date(segment),
        "fee_category": category,
        "fee_category_label": _bank_fee_category_label(category),
    }


def _normalized_statement_business_segment(segment: str) -> str:
    """Remove page/section trailers that are not part of a bank operation."""

    business = re.split(
        r"(?i)\s+(?:"
        r"ИТОГО\s+за\s+период|"
        r"ИСХОДЯЩИЙ\s+ОСТАТОК|"
        r"ВЫПИСКА\s+за\s+период|"
        r"ФИЛИАЛ\s+[\"«]|"
        r"СТРАНИЦА\s+\d+"
        r")",
        str(segment or ""),
        maxsplit=1,
    )[0]
    return _clean_value(business)


def _looks_like_statement_row_start(line: str) -> bool:
    if not re.match(r"^\d{1,2}\.\d{1,2}\.\d{2,4}\b", line):
        return False
    if re.match(
        r"^\d{1,2}\.\d{1,2}\.\d{2,4}\s+\S+\s+\d{2}\b",
        line,
    ):
        return True
    if re.search(r"\b(?:\d[\s-]?){20}\b", line):
        return True
    if re.search(r"\b(?:Документ|Док\.|Плат[её]жное\s+поручение|Поручение)\b", line, flags=re.I):
        return True
    return False


def _statement_non_fee_row_type(segment: str) -> str:
    lower = segment.casefold()
    if any(token in lower for token in ("зачислен", "покупк", "конверс", "purchase of foreign currency")):
        return "conversion_in"
    if any(token in lower for token in ("перевод", "платеж", "платёж", "payment", "adv pmt", "mt103", "swift")):
        return "supplier_payment"
    return "other"


def _statement_fee_category(segment: str) -> str:
    lower = segment.casefold()
    if re.search(r"ндс\s+за\s+(?:вк|валютн)", lower):
        return EXPENSE_CATEGORY_CURRENCY_CONTROL_VAT
    if ("вк" in lower or "валютн" in lower) and "комис" in lower:
        return EXPENSE_CATEGORY_CURRENCY_CONTROL_FEE
    if "комис" in lower and (
        "swift" in lower or "шанх" in lower or "перевод" in lower
    ):
        return EXPENSE_CATEGORY_BANK_TRANSFER_FEE
    if "комис" in lower:
        return EXPENSE_CATEGORY_OTHER_BANK_FEE
    return ""


def _statement_amount_currency(segment: str, *, account_currency: str, row_type: str = "") -> tuple[Decimal | None, str]:
    rub_debit, rub_credit, cny_debit, cny_credit = _statement_turnover_columns(segment)
    if row_type in {"bank_fee", "supplier_payment"}:
        if account_currency == "CNY" and cny_debit is not None and cny_debit > 0:
            return cny_debit, "CNY"
        if account_currency == "RUB" and rub_debit is not None and rub_debit > 0:
            return rub_debit, "RUB"
        if cny_debit is not None and cny_debit > 0:
            return cny_debit, "CNY"
        if rub_debit is not None and rub_debit > 0:
            return rub_debit, "RUB"
    if row_type == "conversion_in":
        if account_currency == "CNY" and cny_credit is not None and cny_credit > 0:
            return cny_credit, "CNY"
        if account_currency == "RUB" and rub_credit is not None and rub_credit > 0:
            return rub_credit, "RUB"
        if cny_credit is not None and cny_credit > 0:
            return cny_credit, "CNY"
        if rub_credit is not None and rub_credit > 0:
            return rub_credit, "RUB"
    labeled = re.search(
        r"(?:Дебет|Списано|Списание|Комиссия|НДС|Debit|Charge)[^\d]{0,40}"
        r"([0-9][\d\s\u00a0\u202f.,]*[,.]\d{1,2})\s*(CNY|RUB|CNH|RMB|РУБ)\b",
        segment,
        flags=re.I,
    )
    if labeled:
        return _parse_decimal(labeled.group(1)), _normalize_statement_currency(labeled.group(2))
    for currency in ("CNY", "RUB", "CNH", "RMB", "РУБ"):
        value = _extract_currency_amount_from_segment(segment, currency)
        if value is not None:
            return value, _normalize_statement_currency(currency)
    values = _extract_decimal_values(segment)
    value = values[-1] if values else None
    return value, account_currency


def _statement_turnover_columns(segment: str) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    account_match = re.search(r"\b(?:\d[\s-]?){20}\b", segment)
    if not account_match:
        return None, None, None, None
    tail = segment[account_match.end() :] if account_match else segment
    values: list[Decimal] = []
    for match in re.finditer(r"(?<![\d./])([0-9][\d\s\u00a0\u202f]*[,.]\d{2})(?![\d./])", tail):
        value = _parse_decimal(match.group(1))
        if value is not None:
            values.append(value)
        if len(values) >= 4:
            break
    while len(values) < 4:
        values.append(Decimal("0"))
    return values[0], values[1], values[2], values[3]


def _extract_currency_amount_from_segment(segment: str, currency: str) -> Decimal | None:
    escaped = re.escape(currency)
    patterns = (
        rf"([0-9][\d\s\u00a0\u202f.,]*[,.]\d{{1,2}})\s*{escaped}\b",
        rf"\b{escaped}\s*([0-9][\d\s\u00a0\u202f.,]*[,.]\d{{1,2}})",
    )
    for pattern in patterns:
        matches = re.findall(pattern, segment, flags=re.I)
        values = [_parse_decimal(match) for match in matches]
        values = [value for value in values if value is not None]
        if values:
            return max(values)
    return None


def _extract_decimal_values(segment: str) -> list[Decimal]:
    values: list[Decimal] = []
    for match in re.finditer(r"\b[0-9][\d\s\u00a0\u202f]*(?:[,.]\d{1,2})\b", segment):
        value = _parse_decimal(match.group(0))
        if value is not None:
            values.append(value)
    return values


def _statement_amount_in_purpose(segment: str) -> Decimal | None:
    return (
        _extract_currency_amount_from_segment(segment, "CNY")
        or _parse_decimal(_first_match(segment, r"([0-9][\d\s\u00a0\u202f.,]*[,.]\d{1,2})\s*(?:юан|yuan)", flags=re.I))
    )


def _extract_statement_operation_number(segment: str) -> str:
    return (
        _first_match(segment, r"операц(?:ии|ия|и)?\s*№\s*([0-9]+)", flags=re.I)
        or _first_match(segment, r"Плат[её]жное\s+поручение\s*№\s*([0-9]+)", flags=re.I)
        or _first_match(segment, r"по\s+платеж[уа]\s*№\s*([0-9]+)", flags=re.I)
        or _first_match(segment, r"(?:swift|шанхай)[^№]{0,40}№\s*([0-9]+)", flags=re.I)
        or _first_match(segment, r"\boperation\s*#?\s*([0-9]+)", flags=re.I)
        or ""
    )


def _extract_statement_counterparty(segment: str) -> str:
    return _clean_value(
        _first_match(segment, r"(?:Контрагент|Получатель|Плательщик|Beneficiary|Counterparty)[:\s]+(.{3,120}?)(?:\s{2,}|$)", flags=re.I)
    )


def _extract_statement_counterparty_account(segment: str) -> str:
    value = _first_match(segment, r"\b((?:\d[\s-]?){20})\b", flags=re.I)
    digits = re.sub(r"\D+", "", value)
    return digits if len(digits) == 20 else ""


def _extract_statement_mt103(segment: str) -> str:
    return (
        _first_match(segment, r"\bMT103[:\s#-]*([A-Za-z0-9/-]+)", flags=re.I)
        or _first_match(segment, r"\b(?:REF|UETR|REFERENCE)[:\s#-]*([A-Za-z0-9/-]{6,})", flags=re.I)
        or ""
    )


def _extract_statement_contract_number(segment: str) -> str:
    return (
        _first_match(segment, r"(?:контракт|contract)\s*(?:№|N|No\.?)?\s*([A-Za-zА-Яа-я0-9/-]+)", flags=re.I)
        or ""
    )


def _extract_statement_contract_date(segment: str) -> str:
    return _parse_date(
        _first_match(segment, r"(?:контракт|contract)[^.\n\r]{0,80}(?:от|dd)\s*(\d{1,2}\.\d{1,2}\.\d{4})", flags=re.I)
    )


def _extract_statement_invoice_number(segment: str) -> str:
    return _first_match(segment, r"(?:инвойс|invoice|inv\.?)\s*(?:№|N|No\.?)?\s*([A-Za-zА-Яа-я0-9/-]+)", flags=re.I)


def _extract_statement_invoice_date(segment: str) -> str:
    return _parse_date(
        _first_match(segment, r"(?:инвойс|invoice|inv\.?)[^.\n\r]{0,80}(?:от|dd)\s*(\d{1,2}\.\d{1,2}\.\d{4})", flags=re.I)
    )


def _window_around(text: str, needle: str, *, radius: int) -> str:
    if not needle:
        return ""
    index = text.find(needle)
    if index < 0:
        return ""
    return text[max(0, index - radius) : index + len(needle) + radius]


def _payment_anchor_from_document(document: Mapping[str, Any]) -> dict[str, Any]:
    amount = _parse_decimal(document.get("cny_amount") or document.get("transfer_amount") or document.get("total_amount"))
    document_number = str(document.get("document_number") or "").strip()
    payment_details = str(document.get("payment_details") or "")
    operation_number = _extract_statement_operation_number(payment_details) or _digits_only(document_number)
    return {
        "document_id": str(document.get("document_id") or ""),
        "document_number": document_number,
        "operation_number": operation_number,
        "amount_cny": _decimal_to_storage(amount),
        "amount_cny_display": _decimal_to_storage(amount),
        "operation_date": _optional_iso_date(document.get("operation_datetime")) or _optional_iso_date(document.get("document_date")),
        "operation_datetime": _normalize_datetime(document.get("operation_datetime")),
        "payment_details": payment_details,
        "contract_number": str(document.get("contract_number") or ""),
        "contract_date": str(document.get("contract_date") or ""),
        "invoice_number": str(document.get("invoice_number") or ""),
        "invoice_date": str(document.get("invoice_date") or ""),
        "mt103_ref": str(document.get("mt103_ref") or ""),
        "beneficiary_account": str(document.get("beneficiary_account") or ""),
    }


def _supplier_payment_dedupe_key(document: Mapping[str, Any]) -> str:
    document_id = str(document.get("document_id") or "").strip()
    if document_id and str(document.get("source") or "") == "financial_document":
        return f"financial:{document_id}"
    amount = _decimal_to_storage(_parse_decimal(document.get("cny_amount") or document.get("transfer_amount") or document.get("total_amount")))
    date_value = _optional_iso_date(document.get("operation_datetime")) or _optional_iso_date(document.get("document_date"))
    operation_number = _extract_statement_operation_number(str(document.get("payment_details") or "")) or _digits_only(document.get("document_number"))
    contract = str(document.get("contract_number") or "").strip()
    invoice = str(document.get("invoice_number") or "").strip()
    return "|".join([operation_number, amount, date_value, contract, invoice]).strip("|")


def _match_statement_anchor(anchor: Mapping[str, Any], rows: list[Mapping[str, Any]], *, shipment: Mapping[str, Any]) -> dict[str, Any]:
    anchor_amount = _parse_decimal(anchor.get("amount_cny"))
    anchor_operation = str(anchor.get("operation_number") or "").strip()
    payment_rows = [row for row in rows if row.get("row_type") == "supplier_payment"]
    best = None
    reasons: list[str] = []
    for row in payment_rows:
        operation_matches = bool(anchor_operation and anchor_operation == str(row.get("operation_number") or ""))
        amount_matches = _decimal_equal(anchor_amount, _parse_decimal(row.get("debit_cny") or row.get("amount")))
        support = _supporting_match_reasons(row, anchor, shipment=shipment)
        if operation_matches and amount_matches:
            best = row
            reasons = ["same operation number", "same CNY amount", *support]
            break
        if amount_matches and support and best is None:
            best = row
            reasons = ["same CNY amount", *support]
    confidence = BANK_FEE_CONFIDENCE_STRONG if best and "same operation number" in reasons and "same CNY amount" in reasons else (
        BANK_FEE_CONFIDENCE_PROBABLE if best and "same CNY amount" in reasons and len(reasons) >= 2 else BANK_FEE_CONFIDENCE_WEAK if best else ""
    )
    return {
        **dict(anchor),
        "statement_payment_row_id": str((best or {}).get("row_id") or ""),
        "confidence": confidence,
        "match_reasons": _dedupe_strings(reasons),
    }


def _match_fee_row_to_anchor(
    row: Mapping[str, Any],
    anchor: Mapping[str, Any],
    anchor_match: Mapping[str, Any],
    *,
    shipment: Mapping[str, Any],
) -> dict[str, Any]:
    anchor_operation = str(anchor.get("operation_number") or "").strip()
    row_operation = str(row.get("operation_number") or "").strip()
    reasons: list[str] = []
    if anchor_operation and row_operation and anchor_operation == row_operation:
        reasons.append("fee row references same operation number")
    amount_in_purpose = _parse_decimal(row.get("amount_in_purpose_cny"))
    if _decimal_equal(_parse_decimal(anchor.get("amount_cny")), amount_in_purpose):
        reasons.append("fee purpose contains same CNY payment amount")
    reasons.extend(_supporting_match_reasons(row, anchor, shipment=shipment))
    if str(anchor_match.get("confidence") or "") == BANK_FEE_CONFIDENCE_STRONG and "fee row references same operation number" in reasons:
        confidence = BANK_FEE_CONFIDENCE_STRONG
    elif "fee purpose contains same CNY payment amount" in reasons and len(reasons) >= 2:
        confidence = BANK_FEE_CONFIDENCE_PROBABLE
    elif "fee row references same operation number" in reasons and len(reasons) >= 2:
        confidence = BANK_FEE_CONFIDENCE_PROBABLE
    elif reasons:
        confidence = BANK_FEE_CONFIDENCE_WEAK
    else:
        confidence = ""
    return {
        "confidence": confidence,
        "match_reasons": _dedupe_strings(reasons),
        "matched_anchor_document_id": str(anchor.get("document_id") or ""),
        "matched_anchor_operation_number": anchor_operation,
        "matched_anchor_amount_cny": _decimal_to_storage(_parse_decimal(anchor.get("amount_cny"))),
    }


def _best_weak_fee_match(row: Mapping[str, Any], anchors: list[Mapping[str, Any]], *, shipment: Mapping[str, Any]) -> dict[str, Any]:
    for anchor in anchors:
        match = _match_fee_row_to_anchor(row, anchor, {}, shipment=shipment)
        if match.get("confidence"):
            return match
    return {"confidence": "", "match_reasons": []}


def _supporting_match_reasons(row: Mapping[str, Any], anchor: Mapping[str, Any], *, shipment: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    header = shipment.get("header") if isinstance(shipment.get("header"), Mapping) else shipment
    header = header if isinstance(header, Mapping) else {}
    row_contract = str(row.get("contract_number") or "")
    anchor_contract = str(anchor.get("contract_number") or header.get("contract_no") or "")
    if row_contract and anchor_contract and _contract_number_key(row_contract) == _contract_number_key(anchor_contract):
        reasons.append("same contract")
    row_invoice = str(row.get("invoice_number") or "")
    anchor_invoice = str(anchor.get("invoice_number") or header.get("invoice_no") or "")
    if row_invoice and anchor_invoice and row_invoice.casefold() == anchor_invoice.casefold():
        reasons.append("same invoice")
    if str(row.get("mt103_ref") or "") and str(row.get("mt103_ref") or "") == str(anchor.get("mt103_ref") or ""):
        reasons.append("same MT103/ref")
    if _date_within_days(str(row.get("operation_date") or ""), str(anchor.get("operation_date") or ""), days=3):
        reasons.append("date window ±3 banking days")
    return _dedupe_strings(reasons)


def _date_within_days(left: str, right: str, *, days: int) -> bool:
    left_iso = _optional_iso_date(left)
    right_iso = _optional_iso_date(right)
    if not left_iso or not right_iso:
        return False
    try:
        return abs((date.fromisoformat(left_iso) - date.fromisoformat(right_iso)).days) <= days
    except ValueError:
        return False


def _digits_only(value: Any) -> str:
    return re.sub(r"\D+", "", str(value or ""))


def _decimal_equal(left: Decimal | None, right: Decimal | None) -> bool:
    if left is None or right is None:
        return False
    return left.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP) == right.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def _statement_row_preview(row: Mapping[str, Any], *, reason: str = "") -> dict[str, Any]:
    return {
        "row_id": str(row.get("row_id") or ""),
        "row_type": str(row.get("row_type") or ""),
        "operation_date": str(row.get("operation_date") or ""),
        "operation_number": str(row.get("operation_number") or ""),
        "fee_category": str(row.get("fee_category") or ""),
        "amount": row.get("amount"),
        "currency": str(row.get("currency") or ""),
        "payment_purpose": str(row.get("payment_purpose") or ""),
        "ignore_reason": reason,
    }


def _ignored_statement_row_reason(row: Mapping[str, Any], anchors: list[Mapping[str, Any]]) -> str:
    if row.get("row_type") == "conversion_in":
        return "conversion row is not an order fee"
    if row.get("row_type") == "bank_fee":
        return "fee row is not linked to this order payment anchor"
    if row.get("row_type") == "supplier_payment":
        return "payment row is not this order anchor" if anchors else "no order payment anchor"
    return "not an importable bank fee row"


def _dedupe_statement_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for row in rows:
        row_id = str(row.get("row_id") or "")
        if row_id in seen:
            continue
        seen.add(row_id)
        result.append(row)
    return result


def _fee_totals_by_currency(rows: list[Mapping[str, Any]]) -> dict[str, str]:
    totals: dict[str, Decimal] = {}
    for row in rows:
        currency = str(row.get("currency") or "").upper()
        amount = _parse_decimal(row.get("amount") or row.get("debit_cny") or row.get("debit_rub"))
        if not currency or amount is None:
            continue
        totals[currency] = totals.get(currency, Decimal("0")) + amount
    return {key: _decimal_to_storage(value) for key, value in sorted(totals.items())}


def _bank_fee_category_label(category: str) -> str:
    return {
        EXPENSE_CATEGORY_BANK_TRANSFER_FEE: "Комиссия за перевод / SWIFT",
        EXPENSE_CATEGORY_CURRENCY_CONTROL_FEE: "Комиссия валютного контроля",
        EXPENSE_CATEGORY_CURRENCY_CONTROL_VAT: "НДС за валютный контроль",
        EXPENSE_CATEGORY_OTHER_BANK_FEE: "Банковская комиссия",
    }.get(category, "")


def _extract_bank_control_unique_contract_number(text: str) -> str:
    value = _first_match(text, r"Уникальный номер контракта\s+([\d\s/]+)\s+от")
    compact = _compact_spaced_code(value)
    return compact if re.fullmatch(r"\d{8}/\d{4}/\d{4}/\d/\d", compact) else compact


def _extract_bank_control_resident(text: str) -> str:
    value = _first_match(text, r"1\.Сведения о резиденте\s+(.+?)\s+1\.2\s+Адрес", flags=re.I | re.S)
    return _clean_multiline_value(value)


def _extract_bank_control_non_resident(text: str) -> str:
    value = _first_match(text, r"2\.Реквизиты нерезидента.*?\n\s*1\s+2\s+3\s+4\s+(.+?)\s+3\.Общие сведения", flags=re.I | re.S)
    cleaned = _clean_multiline_value(value)
    cleaned = re.sub(r"\s+[А-Яа-яЁё]+\s+\d{3}$", "", cleaned).strip()
    return cleaned


def _extract_bank_control_contract(text: str) -> tuple[str, str, str, str, Decimal | None, str]:
    amount_pattern = r"(?:-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[,.]\d{1,2})|[A-Za-zА-Яа-я]+)"
    match = re.search(
        rf"\b([A-Za-zА-Яа-я0-9/-]+)\s+(\d{{1,2}}\.\d{{1,2}}\.\d{{4}})\s+([А-Яа-яA-Za-z]+)\s+(\d{{3}})\s+({amount_pattern})\s+\d{{1,2}}\.\d{{1,2}}\.\d{{4}}",
        text,
        flags=re.I,
    )
    if not match:
        return "", "", "", "", None, ""
    number, raw_date, currency, currency_code, amount = match.groups()
    amount_raw = _clean_value(amount)
    return number, _parse_date(raw_date), currency.upper(), currency_code, _parse_decimal(amount_raw), amount_raw


def _extract_bank_control_payment_operations(text: str) -> list[dict[str, Any]]:
    segment = _extract_bank_control_section(text, "II")
    table_text = _normalize_bank_control_table_text(segment or text)
    amount_pattern = r"-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[,.]\d{1,2})"
    pattern = re.compile(
        rf"(?:^|\s)(?P<row_index>\d{{1,3}})\s+"
        rf"(?P<operation_date>\d{{1,2}}\.\d{{1,2}}\.\d{{4}})\s+"
        rf"(?P<payment_direction>\d+)\s+"
        rf"(?P<operation_type_code>\d{{5}})\s+"
        rf"(?P<payment_currency_code>\d{{3}})\s+"
        rf"(?P<payment_amount>{amount_pattern})\s+"
        rf"(?P<contract_currency_code>\d{{3}})\s+"
        rf"(?P<contract_amount>{amount_pattern})"
        rf"(?:\s+(?P<expected_repatriation_date>\d{{1,2}}\.\d{{1,2}}\.\d{{4}}))?",
        flags=re.I,
    )
    operations: list[dict[str, Any]] = []
    for match in pattern.finditer(table_text):
        payment_amount = _parse_decimal(match.group("payment_amount"))
        contract_amount = _parse_decimal(match.group("contract_amount"))
        operation = {
            "row_index": _int_or_none(match.group("row_index")),
            "operation_date": _parse_date(match.group("operation_date")),
            "payment_direction": _clean_value(match.group("payment_direction")),
            "operation_type_code": _clean_value(match.group("operation_type_code")),
            "payment_currency_code": _clean_value(match.group("payment_currency_code")),
            "payment_amount": _decimal_to_float(payment_amount),
            "contract_currency_code": _clean_value(match.group("contract_currency_code")),
            "contract_amount": _decimal_to_float(contract_amount),
            "expected_repatriation_date": _parse_date(match.group("expected_repatriation_date") or ""),
        }
        operations.append({key: value for key, value in operation.items() if value not in (None, "")})
    if operations:
        return operations
    return _extract_bank_control_payment_operations_columnar(text)


def _extract_bank_control_payment_operations_columnar(text: str) -> list[dict[str, Any]]:
    segment = _extract_bank_control_columnar_section(text)
    if not segment:
        return []
    lines = segment.splitlines()
    entries = _bank_control_layout_entries(lines)
    row_label_index = _bank_control_first_line_index(lines, "№ п/п")
    row_values = _bank_control_columnar_values_around(
        entries,
        row_label_index,
        before=8,
        after=0,
        pattern=r"\d{1,3}",
        known_columns=None,
    )
    if len(row_values) >= 3:
        max_indent = max(row_values)
        row_values.pop(max_indent, None)
    if len(row_values) < 2:
        return []
    known_columns = sorted(row_values)
    operation_date_index = _bank_control_first_line_index(lines, "Дата операции")
    direction_index = _bank_control_first_line_index(lines, "Направление")
    operation_type_index = _bank_control_first_line_index(lines, "Код вида операции")
    currency_indices = _bank_control_line_indices(lines, "код валюты")
    amount_indices = _bank_control_line_indices(lines, "сумма")
    repatriation_index = _bank_control_first_line_index(lines, "Ожидаемые сроки репатриации")
    if (
        operation_date_index < 0
        or direction_index < 0
        or operation_type_index < 0
        or len(currency_indices) < 2
        or len(amount_indices) < 2
    ):
        return []

    operation_dates = _bank_control_columnar_dates_around(
        entries,
        operation_date_index,
        known_columns,
        before=8,
        after=12,
    )
    payment_directions = _bank_control_columnar_values_around(
        entries,
        direction_index,
        before=8,
        after=4,
        pattern=r"\d+",
        known_columns=known_columns,
    )
    operation_types = _bank_control_columnar_values_around(
        entries,
        operation_type_index,
        before=0,
        after=10,
        pattern=r"\d{5}",
        known_columns=known_columns,
    )
    payment_currency_codes = _bank_control_columnar_values_around(
        entries,
        currency_indices[0],
        before=0,
        after=10,
        pattern=r"\d{3}",
        known_columns=known_columns,
    )
    payment_amounts = _bank_control_columnar_values_around(
        entries,
        amount_indices[0],
        before=0,
        after=12,
        pattern=r"-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[,.]\d{1,2})",
        known_columns=known_columns,
    )
    contract_currency_codes = _bank_control_columnar_values_around(
        entries,
        currency_indices[1],
        before=0,
        after=10,
        pattern=r"\d{3}",
        known_columns=known_columns,
    )
    contract_amounts = _bank_control_columnar_values_around(
        entries,
        amount_indices[1],
        before=0,
        after=14,
        pattern=r"-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[,.]\d{1,2})",
        known_columns=known_columns,
    )
    repatriation_dates = (
        _bank_control_columnar_dates_around(
            entries,
            repatriation_index,
            known_columns,
            before=0,
            after=16,
        )
        if repatriation_index >= 0
        else {}
    )

    operations: list[dict[str, Any]] = []
    for column in known_columns:
        payment_amount = _parse_decimal(payment_amounts.get(column))
        contract_amount = _parse_decimal(contract_amounts.get(column))
        operation = {
            "row_index": _int_or_none(row_values.get(column)),
            "operation_date": operation_dates.get(column) or "",
            "payment_direction": _clean_value(payment_directions.get(column) or ""),
            "operation_type_code": _clean_value(operation_types.get(column) or ""),
            "payment_currency_code": _clean_value(payment_currency_codes.get(column) or ""),
            "payment_amount": _decimal_to_float(payment_amount),
            "contract_currency_code": _clean_value(contract_currency_codes.get(column) or ""),
            "contract_amount": _decimal_to_float(contract_amount),
            "expected_repatriation_date": repatriation_dates.get(column) or "",
        }
        if operation.get("row_index") and operation.get("payment_amount") is not None:
            operations.append({key: value for key, value in operation.items() if value not in (None, "")})
    operations.sort(key=lambda item: _int_or_none(item.get("row_index")) or 999999)
    return operations


def _extract_bank_control_section(text: str, section_roman: str) -> str:
    match = re.search(
        rf"Раздел\s+{re.escape(section_roman)}\b.*?(?=\n\s*Раздел\s+[IVXLC]+\b|$)",
        text,
        flags=re.I | re.S,
    )
    return match.group(0) if match else ""


def _extract_bank_control_columnar_section(text: str) -> str:
    heading = re.search(r"Раздел\s+II\b", text, flags=re.I)
    if not heading:
        return ""
    start = text.rfind("\f", 0, heading.start())
    if start < 0:
        start = max(0, heading.start() - 8000)
    end_match = re.search(r"Раздел\s+III\b", text[heading.end() :], flags=re.I)
    end = heading.end() + end_match.start() if end_match else min(len(text), heading.end() + 9000)
    return text[start:end]


def _bank_control_layout_entries(lines: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for index, raw in enumerate(lines):
        value = _clean_value(raw)
        if not value:
            continue
        if not re.fullmatch(r"-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[,.]\d{1,2})|\d{1,2}\.\d{1,2}\.\d{2,4}|\d{1,5}", value):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        entries.append({"line_index": index, "indent": indent, "value": value})
    return entries


def _bank_control_first_line_index(lines: list[str], needle: str) -> int:
    needle_key = needle.casefold()
    for index, line in enumerate(lines):
        if needle_key in _clean_value(line).casefold():
            return index
    return -1


def _bank_control_line_indices(lines: list[str], needle: str) -> list[int]:
    needle_key = needle.casefold()
    return [
        index
        for index, line in enumerate(lines)
        if needle_key in _clean_value(line).casefold()
    ]


def _bank_control_columnar_values_around(
    entries: list[dict[str, Any]],
    line_index: int,
    *,
    before: int,
    after: int,
    pattern: str,
    known_columns: list[int] | None,
) -> dict[int, str]:
    if line_index < 0:
        return {}
    compiled = re.compile(rf"^{pattern}$", flags=re.I)
    values: dict[int, str] = {}
    distances: dict[int, int] = {}
    for entry in entries:
        entry_line = int(entry.get("line_index") or 0)
        if entry_line < line_index - before or entry_line > line_index + after:
            continue
        value = str(entry.get("value") or "")
        if not compiled.fullmatch(value):
            continue
        column = _bank_control_nearest_column(int(entry.get("indent") or 0), known_columns)
        if column is None:
            continue
        distance = abs(entry_line - line_index)
        if column not in values or distance < distances.get(column, 999999):
            values[column] = value
            distances[column] = distance
    return values


def _bank_control_columnar_dates_around(
    entries: list[dict[str, Any]],
    line_index: int,
    known_columns: list[int],
    *,
    before: int,
    after: int,
) -> dict[int, str]:
    parts_by_column: dict[int, list[str]] = {column: [] for column in known_columns}
    for entry in entries:
        entry_line = int(entry.get("line_index") or 0)
        if entry_line < line_index - before or entry_line > line_index + after:
            continue
        value = str(entry.get("value") or "")
        if not (re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{2,4}", value) or re.fullmatch(r"\d{1,2}", value)):
            continue
        column = _bank_control_nearest_column(int(entry.get("indent") or 0), known_columns)
        if column is None:
            continue
        parts_by_column.setdefault(column, []).append(value)
    result: dict[int, str] = {}
    for column, parts in parts_by_column.items():
        parsed = _bank_control_combine_date_fragments(parts)
        if parsed:
            result[column] = parsed
    return result


def _bank_control_nearest_column(indent: int, known_columns: list[int] | None) -> int | None:
    if not known_columns:
        return indent
    nearest = min(known_columns, key=lambda column: abs(column - indent))
    return nearest if abs(nearest - indent) <= 8 else None


def _bank_control_combine_date_fragments(parts: list[str]) -> str:
    date_index = next((index for index, part in enumerate(parts) if "." in part), -1)
    date_part = parts[date_index] if date_index >= 0 else ""
    suffix = ""
    if date_index >= 0:
        for part in reversed(parts[:date_index]):
            if part.isdigit() and "." not in part:
                suffix = part
                break
        if not suffix:
            for part in parts[date_index + 1 :]:
                if part.isdigit() and "." not in part:
                    suffix = part
                    break
    match = re.fullmatch(r"(\d{1,2}\.\d{1,2}\.)(\d{2,3})", date_part)
    if match:
        prefix, year = match.groups()
        needed = 4 - len(year)
        if suffix and len(suffix) >= needed:
            return _parse_date(prefix + year + suffix[:needed])
    if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", date_part):
        return _parse_date(date_part)
    for part in parts:
        if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", part):
            parsed = _parse_date(part)
            if parsed:
                return parsed
    return ""


def _normalize_bank_control_table_text(value: Any) -> str:
    text = _clean_value(value)
    for _ in range(3):
        text = re.sub(r"(\d{1,2}\.\d{1,2}\.\d{2})\s+(\d{2})(?=\D|$)", r"\1\2", text)
        text = re.sub(r"(\d{1,2}\.\d{1,2}\.\d{3})\s+(\d)(?=\D|$)", r"\1\2", text)
    return text


def _extract_bank_control_payment(text: str) -> tuple[str, Decimal | None, str]:
    operations = _extract_bank_control_payment_operations(text)
    first_operation = operations[0] if operations else {}
    return (
        str(first_operation.get("operation_date") or ""),
        _parse_decimal(first_operation.get("payment_amount")),
        str(first_operation.get("payment_currency_code") or ""),
    )


def _extract_bank_control_balance(text: str) -> tuple[str, Decimal | None]:
    for line in reversed(_text_to_lines(text)):
        if not re.match(r"^\d{1,2}\.\d{1,2}\.\d{4}\s+\d{3}\s+", line):
            continue
        numbers = re.findall(r"-?\d[\d .,\u00a0\u202f]*[,.]\d{2}", line)
        if not numbers:
            continue
        return _parse_date(line), _parse_decimal(numbers[-1])
    return "", None


def _extract_bank_transfer_execution(text: str) -> tuple[str, str]:
    match = re.search(r"\b(Исполнен|Отклон[её]н|Принят|В обработке)\b\s+(\d{1,2}\.\d{1,2}\.\d{4}\s+в\s+\d{1,2}:\d{2}:\d{2})", text, flags=re.I)
    if match:
        return _clean_value(match.group(1)), _normalize_bank_transfer_execution_time(match.group(2))
    status = _first_match(text[:500], r"\b(Исполнен|Отклон[её]н|Принят|В обработке)\b")
    time_value = _first_match(text[:500], r"(\d{1,2}\.\d{1,2}\.\d{4}\s+в\s+\d{1,2}:\d{2}:\d{2})")
    return status, _normalize_bank_transfer_execution_time(time_value)


def _normalize_bank_transfer_execution_time(value: Any) -> str:
    raw = _clean_value(value)
    if not raw:
        return ""
    return re.sub(r"\s+в\s+", " ", raw, flags=re.I)


def _extract_bank_transfer_debit_account(text: str) -> str:
    value = _first_match(text, r"Please debit our account with\s+you\):\s*([\d\s]+)", flags=re.I)
    digits = _compact_bank_transfer_account(value)
    if digits:
        return digits
    segment = _bank_transfer_segment(text, ("Please debit our account", "Сумму перевода просим списать"), ("Валюта", "Currency Code"))
    return _first_bank_transfer_account(segment)


def _extract_bank_transfer_currency(text: str) -> str:
    value = _extract_bank_transfer_labeled_value(text, ("Валюта", "Currency Code"))
    currency = _first_match(value, r"\b([A-Z]{3})\b")
    if currency:
        return currency.upper()
    match = re.search(r"(?:Валюта|Currency Code).*?\b([A-Z]{3})\b", text, flags=re.I | re.S)
    return match.group(1).upper() if match else ""


def _extract_bank_transfer_amount(text: str) -> Decimal | None:
    amount, _words = _extract_bank_transfer_amount_and_words(text)
    return amount


def _extract_bank_transfer_amount_and_words(text: str) -> tuple[Decimal | None, str]:
    label_amount = _extract_bank_transfer_labeled_value(text, ("Сумма перевода", "Amount of transfer"))
    amount = _parse_decimal(_first_match(label_amount, r"([0-9][\d .,\u00a0\u202f]*[,.]\d{2})"))
    amount_words = _extract_bank_transfer_amount_words(text)
    if amount is not None:
        return amount, amount_words
    match = re.search(
        r"Amount of transfer\s*\(in figures and in writing\)\s*(?:32\s+)?([0-9][\d .,\u00a0\u202f]*[,.]\d{2})(.*?)(?=\n\s*(?:Отправитель|Ordering Customer|\b50\b)|$)",
        text,
        flags=re.I | re.S,
    )
    if match:
        return _parse_decimal(match.group(1)), amount_words or _clean_multiline_value(match.group(2))
    match = re.search(r"\b32\s+([0-9][\d .,\u00a0\u202f]*[,.]\d{2})(.*?)(?=\n\s*(?:Отправитель|Ordering Customer|\b50\b)|$)", text, flags=re.I | re.S)
    if match:
        return _parse_decimal(match.group(1)), amount_words or _clean_multiline_value(match.group(2))
    return None, ""


def _extract_bank_transfer_beneficiary_account(text: str) -> str:
    value = _first_match(text, r"Account number \(IBAN\)\s*([\d\s]+)\s+Наименование", flags=re.I)
    digits = _compact_bank_transfer_account(value)
    if digits:
        return digits
    segment = _bank_transfer_segment(text, ("Получатель", "Account number (IBAN)"), ("Назначение платежа", "Details of payment", "70"))
    return _first_bank_transfer_account(segment)


def _extract_bank_transfer_contract_ref(payment_details: str, text: str = "") -> str:
    haystacks = [payment_details, text]
    for haystack in haystacks:
        match = re.search(
            r"\b(CONTRACT\s+(?:NO\.?\s*)?[A-Za-zА-Яа-я0-9/-]+(?:\s+(?:DD|DATED)\s*(?:\d{1,2}\.\d{1,2}\.\d{4})?)?)\b",
            haystack,
            flags=re.I,
        )
        if match:
            return _clean_value(match.group(1)).upper()
    match = re.search(r"\b(контракт\s*(?:№\s*)?[A-Za-zА-Яа-я0-9/-]+\s*(?:от|DD)\s*\d{1,2}\.\d{1,2}\.\d{4})\b", payment_details, flags=re.I)
    if match:
        return _clean_value(match.group(1))
    return ""


def _extract_bank_transfer_contract_parts(contract_ref: str) -> tuple[str, str]:
    match = re.search(
        r"(?:CONTRACT|контракт)\s*(?:(?:NO\.?|№)\s*)?([A-Za-zА-Яа-я0-9/-]+)(?:\s*(?:DD|DATED|от)\s*(\d{1,2}\.\d{1,2}\.\d{4})?)?",
        contract_ref,
        flags=re.I,
    )
    if not match:
        return "", ""
    return _clean_value(match.group(1)), _parse_date(match.group(2) or "")


def _extract_bank_transfer_charges_mode(text: str) -> str:
    match = re.search(
        r"Расходы и комиссии по переводу.*?(?=Продленный операционный день|Расходы и комиссии по переводу списать)",
        text,
        flags=re.I | re.S,
    )
    haystack = match.group(0) if match else text
    if re.search(r"\bOUR\b", haystack):
        return "OUR"
    if re.search(r"\bSHA\b", haystack):
        return "SHA"
    if re.search(r"\bBEN\b", haystack):
        return "BEN"
    return ""


def _extract_bank_transfer_amount_words(text: str) -> str:
    value = _extract_bank_transfer_labeled_value(text, ("(цифрами и прописью)", "(in figures and in writing)"))
    if value and not re.search(r"[0-9][\d .,\u00a0\u202f]*[,.]\d{2}", value):
        return value
    match = re.search(
        r"\b32\s+[0-9][\d .,\u00a0\u202f]*[,.]\d{2}\s+(.+?)(?=\n\s*(?:Отправитель|Ordering Customer|\b50\b)|$)",
        text,
        flags=re.I | re.S,
    )
    return _clean_multiline_value(match.group(1)) if match else ""


def _clean_beneficiary_customer(block: str, account: str) -> str:
    for line in _bank_transfer_content_lines(block):
        if account and re.sub(r"\D+", "", line) == account:
            continue
        return _clean_value(re.sub(r"^\s*59\s+", "", line))
    return ""


def _extract_block_between(text: str, start_pattern: str, end_pattern: str) -> str:
    match = re.search(start_pattern + r"\s*(.*?)\s*" + end_pattern, text, flags=re.I | re.S)
    return match.group(1) if match else ""


def _extract_bank_transfer_section_by_labels(
    text: str,
    start_markers: tuple[str, ...],
    stop_markers: tuple[str, ...],
) -> str:
    section: list[str] = []
    collecting = False
    for line in _text_to_lines(text):
        if collecting and _bank_transfer_line_has_marker(line, stop_markers):
            break
        if not collecting and _bank_transfer_line_has_marker(line, start_markers):
            collecting = True
        if collecting:
            section.append(line)
    return "\n".join(section)


def _extract_bank_transfer_tag_block(text: str, tag: str, stop_markers: tuple[str, ...]) -> str:
    lines = _text_to_lines(text)
    result: list[str] = []
    collecting = False
    for line in lines:
        if not collecting:
            value = _bank_transfer_value_after_tag(line, tag)
            if value is None:
                continue
            collecting = True
            if value:
                result.append(value)
            continue
        if _bank_transfer_line_has_other_tag(line, tag) or _bank_transfer_line_has_marker(line, stop_markers):
            break
        result.append(line)
    return "\n".join(result)


def _bank_transfer_line_has_marker(line: str, markers: tuple[str, ...]) -> bool:
    haystack = _clean_value(line).casefold()
    for marker in markers:
        cleaned = _clean_value(marker).casefold()
        if not cleaned:
            continue
        if re.fullmatch(r"\d{2}[A-Z]?", marker, flags=re.I):
            if re.search(rf"(?:^|\s){re.escape(marker)}(?:\s|$)", line, flags=re.I):
                return True
        elif cleaned in haystack:
            return True
    return False


def _bank_transfer_line_has_other_tag(line: str, current_tag: str) -> bool:
    for tag in ("32", "50", "56", "57", "59", "70", "72", "77B"):
        if tag == current_tag:
            continue
        if _bank_transfer_value_after_tag(line, tag) is not None:
            return True
    return False


def _bank_transfer_value_after_tag(line: str, tag: str) -> str | None:
    cleaned = _clean_value(line)
    match = re.search(rf"(?:^|\s){re.escape(tag)}(?:\s+|$)(.*)$", cleaned, flags=re.I)
    if not match:
        return None
    return _clean_value(match.group(1))


def _extract_bank_transfer_field_block(text: str, tag: str, next_tags: tuple[str, ...]) -> str:
    label_sections = {
        "50": (("Отправитель", "Ordering Customer"), ("Банк-посредник", "Intermediary Institution", "56")),
        "56": (("Банк-посредник", "Intermediary Institution"), ("Банк получателя", "Account with Institution", "57")),
        "57": (("Банк получателя", "Account with Institution"), ("Получатель", "Account number", "59")),
        "59": (("Получатель", "Account number", "Beneficiary Customer"), ("Назначение платежа", "Details of payment", "70")),
    }
    section = ""
    if tag in label_sections:
        start_markers, stop_markers = label_sections[tag]
        section = _extract_bank_transfer_section_by_labels(text, start_markers, stop_markers)
    tag_block = _extract_bank_transfer_tag_block(text, tag, next_tags)
    return "\n".join(_dedupe_strings([section, tag_block]))


def _extract_bank_transfer_payment_details(text: str) -> str:
    labeled = _extract_bank_transfer_labeled_value(text, ("Назначение платежа", "Details of payment"))
    if labeled:
        return labeled
    block = _extract_bank_transfer_optional_block(text, "70", ("72", "77B", "Расходы и комиссии"))
    contract_ref = _extract_bank_transfer_contract_ref(block, text)
    if contract_ref and (not block or "CONTRACT" not in block.upper()):
        return contract_ref
    return block or _first_match(text, r"Details of payment\s*70\s*([^\n\r]+)")


def _extract_bank_transfer_optional_block(text: str, tag: str, stop_markers: tuple[str, ...]) -> str:
    label_values = {
        "70": ("Назначение платежа", "Details of payment"),
        "72": ("Дополнительная информация", "Sender to Receiver Information"),
        "77B": ("Информация для регулирующих органов", "Regulatory reporting"),
    }
    labeled = _extract_bank_transfer_labeled_value(text, label_values.get(tag, ()))
    if labeled:
        return labeled
    block = _extract_bank_transfer_tag_block(text, tag, stop_markers)
    return _clean_multiline_value("\n".join(_bank_transfer_content_lines(block)))


def _clean_bank_transfer_party_name(block: str) -> str:
    lines = _bank_transfer_content_lines(block)
    return _clean_value(lines[0] if lines else "")


def _clean_bank_transfer_party_address(block: str, *, skip_account: str = "") -> str:
    lines = _bank_transfer_content_lines(block)
    if skip_account:
        lines = [line for line in lines if re.sub(r"\D+", "", line) != skip_account]
    address_lines = []
    for line in lines[1:]:
        if re.search(r"\b(?:CODE\s+COUNTRY|INN|КПП|ОКПО|ОГРН)\b", line, flags=re.I):
            continue
        if re.fullmatch(r"[A-Z]{2}", line):
            continue
        address_lines.append(line)
    return _clean_value(" ".join(address_lines))


def _clean_bank_transfer_block_value(block: str) -> str:
    return _clean_multiline_value("\n".join(_bank_transfer_content_lines(block)))


def _extract_bank_transfer_labeled_value(text: str, labels: tuple[str, ...]) -> str:
    for line in _text_to_lines(text):
        value = _bank_transfer_value_from_labeled_line(line, labels)
        if value:
            return value
    return ""


def _bank_transfer_value_from_labeled_line(line: str, labels: tuple[str, ...]) -> str:
    cleaned = _clean_value(line)
    for label in labels:
        stripped = _strip_bank_transfer_label(cleaned, label)
        if stripped is None:
            continue
        value = _strip_bank_transfer_leading_tag(stripped)
        if value and not _is_bank_transfer_label_only_line(value):
            return value
    return ""


def _bank_transfer_value_from_line(line: str) -> str:
    cleaned = _strip_bank_transfer_leading_tag(_clean_value(line))
    if not cleaned or re.fullmatch(r"\d{1,3}[A-Z]?", cleaned, flags=re.I):
        return ""
    for label in _bank_transfer_value_labels():
        stripped = _strip_bank_transfer_label(cleaned, label)
        if stripped is None:
            continue
        cleaned = _strip_bank_transfer_leading_tag(stripped)
        break
    if not cleaned or _is_bank_transfer_label_only_line(cleaned):
        return ""
    return cleaned


def _strip_bank_transfer_label(line: str, label: str) -> str | None:
    cleaned = _clean_value(line)
    label_clean = _clean_value(label)
    if not label_clean:
        return None
    escaped = re.escape(label_clean).replace(r"\*", r"\*?")
    match = re.match(rf"^{escaped}\s*[:：,-]?\s*(.*)$", cleaned, flags=re.I)
    if not match:
        return None
    return _clean_value(re.sub(r"^[*:\-–— ]+", "", match.group(1)))


def _strip_bank_transfer_leading_tag(value: str) -> str:
    return _clean_value(re.sub(r"^(?:32|50|56|57|59|70|72|77B)\s+", "", _clean_value(value), flags=re.I))


def _is_bank_transfer_label_only_line(line: str) -> bool:
    cleaned = _clean_value(line)
    if not cleaned:
        return True
    if re.fullmatch(r"\d{1,3}[A-Z]?", cleaned, flags=re.I):
        return True
    lower = cleaned.casefold()
    label_fragments = (
        "наименование",
        "ordering customer",
        "банк-посредник",
        "intermediary institution",
        "банк получателя",
        "account with institution",
        "получатель",
        "account number",
        "beneficiary customer",
        "назначение платежа",
        "details of payment",
        "дополнительная информация",
        "sender to receiver information",
        "информация для регулирующих органов",
        "regulatory reporting",
        "swift",
        "national clearing code",
        "номер счета",
        "bic",
    )
    return any(fragment in lower for fragment in label_fragments)


def _bank_transfer_value_labels() -> tuple[str, ...]:
    return (
        "Отправитель*",
        "(Наименование, адрес, город, страна, ИНН,",
        "КПП, ОКПО и/или ОГРН)",
        "Ordering Customer (Name, address, city, country)",
        "Банк-посредник**",
        "(SWIFT, национальный клиринговый код,",
        "Счет в Банке-посреднике, SWIFT,",
        "национальный клиринговый код,",
        "наименование, город, страна)",
        "наименование, город, страна",
        "Intermediary Institution (SWIFT BIC, national clearing",
        "code, name, city, country)",
        "Банк получателя*",
        "Account with Institution, Beneficiary’s bank (SWIFT",
        "Account with Institution, Beneficiary's bank (SWIFT",
        "BIC, national clearing code, name, city, country)",
        "Получатель*",
        "Номер счета (IBAN)",
        "Account number (IBAN)",
        "Наименование, адрес, город, страна",
        "Beneficiary Customer (Name, address, city, country)",
        "Назначение платежа*",
        "Details of payment",
        "Дополнительная информация**",
        "Sender to Receiver Information",
        "Информация для регулирующих органов**",
        "Regulatory reporting",
    )


def _compact_bank_transfer_account(value: Any) -> str:
    digits = re.sub(r"\D+", "", str(value or ""))
    return digits if 12 <= len(digits) <= 34 else ""


def _first_bank_transfer_account(text: str) -> str:
    for match in re.finditer(r"(?:\d[\s\u00a0\u202f]*){12,34}", str(text or "")):
        digits = _compact_bank_transfer_account(match.group(0))
        if digits:
            return digits
    return ""


def _bank_transfer_segment(text: str, start_markers: tuple[str, ...], stop_markers: tuple[str, ...]) -> str:
    lines = _text_to_lines(text)
    result: list[str] = []
    collecting = False
    for line in lines:
        if not collecting and _bank_transfer_line_has_marker(line, start_markers):
            collecting = True
        if collecting and result and _bank_transfer_line_has_marker(line, stop_markers):
            break
        if collecting:
            result.append(line)
    return "\n".join(result)


def _bank_transfer_content_lines(block: str) -> list[str]:
    lines = _text_to_lines(block)
    result: list[str] = []
    for line in lines:
        cleaned = _bank_transfer_value_from_line(line)
        if not cleaned or re.fullmatch(r"\d{1,3}[A-Z]?", cleaned):
            continue
        if cleaned not in result:
            result.append(cleaned)
    return result


def _extract_bank_transfer_swift_bic(block: str) -> str:
    matches = re.findall(r"\b([A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?)\b", block)
    if not matches:
        return ""
    preferred = [item for item in matches if len(item) == 11 or item.endswith("XXX")]
    return (preferred or matches)[-1]


def _extract_bank_transfer_country(block: str) -> str:
    lines = _bank_transfer_content_lines(block)
    for line in reversed(lines):
        if re.fullmatch(r"[A-Z]{2}", line):
            return line
    code = _first_match(block, r"CODE\s+COUNTRY\s*:\s*([A-Z]{2})")
    return code


def _extract_bank_transfer_bank_address(block: str, *, swift_bic: str) -> str:
    lines = _bank_transfer_content_lines(block)
    address_lines: list[str] = []
    swift_seen = False
    for line in lines:
        if swift_bic and swift_bic in line:
            swift_seen = True
            continue
        if not swift_seen:
            continue
        if re.fullmatch(r"[A-Z]{2}", line):
            continue
        address_lines.append(line)
    return _clean_value(" ".join(address_lines))


def _append_missing_warnings(warnings: list[str], normalized: Mapping[str, Any], labels_by_field: Mapping[str, str]) -> None:
    missing = [label for field, label in labels_by_field.items() if not normalized.get(field)]
    if missing:
        warnings.append("Parser needs review: missing " + ", ".join(missing))


def apply_supplier_order_document_match(document: Mapping[str, Any], shipment: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(document)
    source_normalized = dict(payload.get("normalized_parse") or {})
    document_type = str(
        payload.get("document_type") or source_normalized.get("document_type") or ""
    ).strip()
    if document_type not in ORDER_MATCH_DOCUMENT_TYPES:
        return payload
    payload["document_type"] = document_type
    normalized = _resolve_bank_transfer_contract_from_canonical_package(
        source_normalized,
        shipment,
    )
    payload["normalized_parse"] = normalized
    match = verify_supplier_order_document_match(payload, shipment)
    normalized.update(match)
    payload["normalized_parse"] = normalized
    payload.update(match)
    warnings = _dedupe_strings([*_string_list(payload.get("warnings")), *_string_list(match.get("order_match_warnings"))])
    if normalized.get("contract_resolution"):
        warnings = _remove_resolved_missing_warning(warnings, "contract date")
    payload["warnings"] = warnings
    if (
        match.get("order_match_status") in {ORDER_MATCH_STATUS_NEEDS_REVIEW, ORDER_MATCH_STATUS_MISMATCH}
        and str(payload.get("parse_status") or "") == FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED
    ):
        payload["parse_status"] = FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
    elif (
        document_type == FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION
        and match.get("order_match_status") == ORDER_MATCH_STATUS_MATCHED
        and not _bank_transfer_missing_critical_fields(normalized)
        and str(payload.get("parse_status") or "") == FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
        and bool(normalized.get("contract_resolution"))
    ):
        # The source PDF stays immutable. A missing contract date may be
        # resolved only from the invoice's explicit canonical contract link
        # after exact number, currency, and amount checks.
        payload["parse_status"] = FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED
    return payload


def _remove_resolved_missing_warning(warnings: list[str], resolved_label: str) -> list[str]:
    prefix = "Parser needs review: missing "
    result: list[str] = []
    for warning in warnings:
        if not warning.startswith(prefix):
            result.append(warning)
            continue
        missing = [item.strip() for item in warning[len(prefix):].split(",") if item.strip()]
        remaining = [item for item in missing if item != resolved_label]
        if remaining:
            result.append(prefix + ", ".join(remaining))
    return _dedupe_strings(result)


def _resolve_bank_transfer_contract_from_canonical_package(
    normalized: Mapping[str, Any],
    shipment: Mapping[str, Any],
) -> dict[str, Any]:
    payload = dict(normalized)
    if str(payload.get("document_type") or "") != FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION:
        return payload
    order = _supplier_order_identity(shipment)
    order_number = str(order.get("contract_number") or "").strip()
    order_date = str(order.get("contract_date") or "").strip()
    parsed_number = str(payload.get("contract_number") or "").strip()
    if not parsed_number:
        parsed_number, _ = _contract_parts_from_ref(
            str(payload.get("contract_ref") or payload.get("payment_details") or "")
        )
    if (
        not order_number
        or not order_date
        or not parsed_number
        or _contract_number_key(order_number) != _contract_number_key(parsed_number)
    ):
        return payload
    if not _supplier_order_amount_match_reason(
        order,
        {
            "amount": payload.get("transfer_amount") or payload.get("total_amount"),
            "currency": payload.get("currency"),
        },
    ):
        return payload
    payload["contract_number"] = order_number
    if not payload.get("contract_date"):
        payload["contract_date"] = order_date
        payload["contract_resolution"] = {
            "source": "canonical_invoice_contract_package",
            "contract_number": order_number,
            "contract_date": order_date,
            "checks": {
                "contract_number_exact": True,
                "invoice_amount_and_currency_match": True,
            },
        }
    return payload


def _supplier_order_shipment_with_linked_contract(
    runtime: RegistryUploadDbBackedRuntime,
    shipment: Mapping[str, Any],
) -> dict[str, Any]:
    payload = dict(shipment)
    source = payload.get("header") if isinstance(payload.get("header"), Mapping) else payload
    header = dict(source)
    invoice_document_id = str(header.get("invoice_document_id") or "").strip()
    if not invoice_document_id:
        return payload
    link = runtime.load_invoice_contract_link(invoice_document_id)
    if link is None:
        return payload
    contract = runtime.load_trade_document(str(link.get("contract_document_id") or ""))
    if contract is None or str(contract.get("status") or "") != TRADE_DOCUMENT_STATUS_ACTIVE:
        return payload
    header["contract_document_id"] = str(contract.get("document_id") or "")
    header["contract_no"] = str(contract.get("number") or header.get("contract_no") or "")
    header["contract_date"] = str(contract.get("document_date") or header.get("contract_date") or "")
    if isinstance(payload.get("header"), Mapping):
        payload["header"] = header
    else:
        payload.update(header)
    return payload


def verify_supplier_order_document_match(document: Mapping[str, Any], shipment: Mapping[str, Any]) -> dict[str, Any]:
    document_type = str(document.get("document_type") or "").strip()
    normalized = dict(document.get("normalized_parse") or {})
    order_identity = _supplier_order_identity(shipment)
    document_identity = _supplier_order_document_identity(document)
    reasons: list[str] = []
    warnings: list[str] = []
    order_contract_number = str(order_identity.get("contract_number") or "")
    order_contract_date = str(order_identity.get("contract_date") or "")
    document_contract_number = str(document_identity.get("contract_number") or "")
    document_contract_date = str(document_identity.get("contract_date") or "")
    number_matches = bool(order_contract_number and document_contract_number and _contract_number_key(order_contract_number) == _contract_number_key(document_contract_number))
    date_matches = bool(order_contract_date and document_contract_date and order_contract_date == document_contract_date)
    status = ORDER_MATCH_STATUS_NEEDS_REVIEW

    if document_type not in ORDER_MATCH_DOCUMENT_TYPES:
        return {
            "order_match_status": "",
            "order_match_reasons": [],
            "order_match_warnings": [],
            "matched_contract_number": "",
            "matched_contract_date": "",
        }

    if not order_contract_number:
        warnings.append("Не удалось проверить соответствие заказу: в заказе не указан номер контракта.")
    if not document_contract_number:
        warnings.append("Не удалось проверить соответствие заказу: в документе не распознан номер контракта.")

    if order_contract_number and document_contract_number and not number_matches:
        status = ORDER_MATCH_STATUS_MISMATCH
        warnings.append(
            "Документ, вероятно, относится к другому заказу: "
            f"контракт документа {document_contract_number}, контракт заказа {order_contract_number}."
        )
    elif number_matches and order_contract_date and document_contract_date and not date_matches:
        status = ORDER_MATCH_STATUS_MISMATCH
        warnings.append(
            "Документ, вероятно, относится к другому заказу: "
            f"дата контракта документа {document_contract_date}, дата контракта заказа {order_contract_date}."
        )
    elif number_matches and date_matches:
        status = ORDER_MATCH_STATUS_MATCHED
        reasons.append(f"Контракт совпадает: {order_contract_number} от {order_contract_date}.")
    elif number_matches:
        status = ORDER_MATCH_STATUS_PROBABLE_MATCH
        reasons.append(f"Номер контракта совпадает: {order_contract_number}.")
    elif warnings:
        status = ORDER_MATCH_STATUS_NEEDS_REVIEW

    amount_reason = _supplier_order_amount_match_reason(order_identity, document_identity)
    if amount_reason:
        reasons.append(amount_reason)
    vendor_reason = _supplier_order_vendor_match_reason(order_identity, document_identity)
    if vendor_reason:
        reasons.append(vendor_reason)

    if status == ORDER_MATCH_STATUS_NEEDS_REVIEW and not warnings:
        warnings.append("Не удалось проверить соответствие заказу: не распознаны сильные признаки контракта.")

    matched_contract_number = order_contract_number if number_matches else ""
    matched_contract_date = order_contract_date if date_matches else ""
    if normalized.get("unique_contract_registration_number"):
        reasons.append("УНК распознан: " + str(normalized.get("unique_contract_registration_number")))
    payment_operation_match: dict[str, Any] = {}
    if document_type == FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT:
        payment_operation_match = _bank_control_payment_operation_match(order_identity, normalized)
        reasons.extend(_string_list(payment_operation_match.get("payment_operation_match_reasons")))
        warnings.extend(_string_list(payment_operation_match.get("payment_operation_match_warnings")))
        if (
            payment_operation_match.get("payment_operation_match_status") != ORDER_MATCH_STATUS_MATCHED
            and status not in {ORDER_MATCH_STATUS_MISMATCH, ORDER_MATCH_STATUS_NEEDS_REVIEW}
        ):
            status = ORDER_MATCH_STATUS_NEEDS_REVIEW

    return {
        "order_match_status": status,
        "order_match_reasons": _dedupe_strings(reasons),
        "order_match_warnings": _dedupe_strings(warnings),
        "matched_contract_number": matched_contract_number,
        "matched_contract_date": matched_contract_date,
        **payment_operation_match,
    }


def _supplier_order_identity(shipment: Mapping[str, Any]) -> dict[str, Any]:
    source = shipment.get("header") if isinstance(shipment.get("header"), Mapping) else shipment
    metadata = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
    return {
        "invoice_no": str(source.get("invoice_no") or metadata.get("invoice_no") or ""),
        "invoice_date": _optional_iso_date(source.get("invoice_date") or metadata.get("invoice_date")),
        "invoice_amount": _parse_decimal(source.get("invoice_amount_total") if source.get("invoice_amount_total") is not None else metadata.get("declared_invoice_total")),
        "currency": str(source.get("currency") or metadata.get("currency") or "").strip().upper(),
        "contract_number": str(source.get("contract_no") or metadata.get("contract_no") or ""),
        "contract_date": _optional_iso_date(source.get("contract_date") or metadata.get("contract_date")),
        "supplier": str(source.get("supplier_name") or metadata.get("supplier_name") or ""),
    }


def _supplier_order_document_identity(document: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(document.get("normalized_parse") or {})
    document_type = str(document.get("document_type") or normalized.get("document_type") or "")
    contract_number = str(normalized.get("contract_number") or "")
    contract_date = _optional_iso_date(normalized.get("contract_date"))
    if not contract_number or not contract_date:
        extracted_number, extracted_date = _contract_parts_from_ref(
            str(normalized.get("contract_ref") or document.get("contract_ref") or normalized.get("payment_details") or normalized.get("contract") or "")
        )
        contract_number = contract_number or extracted_number
        contract_date = contract_date or extracted_date
    if document_type == FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT:
        amount = None
    else:
        amount = (
            _parse_decimal(normalized.get("transfer_amount"))
            or _parse_decimal(normalized.get("payment_operation_amount"))
            or _parse_decimal(normalized.get("contract_amount"))
            or _parse_decimal(normalized.get("total_amount"))
            or _parse_decimal(document.get("total_amount"))
        )
    vendor = str(
        normalized.get("beneficiary_customer")
        or normalized.get("non_resident_vendor")
        or normalized.get("vendor")
        or document.get("vendor")
        or ""
    )
    return {
        "contract_number": contract_number,
        "contract_date": contract_date,
        "contract_ref": str(normalized.get("contract_ref") or document.get("contract_ref") or ""),
        "amount": amount,
        "currency": str(normalized.get("currency") or document.get("currency") or normalized.get("payment_operation_currency_code") or normalized.get("contract_currency_code") or "").strip().upper(),
        "vendor": vendor,
    }


def _contract_parts_from_ref(value: str) -> tuple[str, str]:
    match = re.search(
        r"(?:CONTRACT|контракт|договор)\s*(?:(?:NO\.?|№)\s*)?([A-Za-zА-Яа-я0-9/-]+)(?:\s*(?:DD|DATED|от)\s*(\d{1,2}\.\d{1,2}\.\d{4})?)?",
        value,
        flags=re.I,
    )
    if not match:
        return "", ""
    return _clean_value(match.group(1)), _parse_date(match.group(2) or "")


def _contract_number_key(value: str) -> str:
    return re.sub(r"[^0-9A-ZА-Я/.-]+", "", str(value or "").upper())


def _supplier_order_amount_match_reason(order_identity: Mapping[str, Any], document_identity: Mapping[str, Any]) -> str:
    order_amount = _parse_decimal(order_identity.get("invoice_amount"))
    document_amount = _parse_decimal(document_identity.get("amount"))
    if order_amount is None or document_amount is None or order_amount <= 0 or document_amount <= 0:
        return ""
    order_currency = _currency_match_key(order_identity.get("currency"))
    document_currency = _currency_match_key(document_identity.get("currency"))
    if order_currency and document_currency and order_currency != document_currency:
        return ""
    tolerance = max(Decimal("0.01"), order_amount.copy_abs() * Decimal("0.001"))
    if abs(order_amount - document_amount) <= tolerance:
        return "Сумма и валюта совпадают с invoice."
    return ""


def _supplier_order_vendor_match_reason(order_identity: Mapping[str, Any], document_identity: Mapping[str, Any]) -> str:
    order_vendor = _party_key(str(order_identity.get("supplier") or ""))
    document_vendor = _party_key(str(document_identity.get("vendor") or ""))
    if not order_vendor or not document_vendor:
        return ""
    if order_vendor in document_vendor or document_vendor in order_vendor:
        return "Контрагент совпадает по названию."
    return ""


def _party_key(value: str) -> str:
    return re.sub(r"[^0-9A-ZА-Я]+", "", str(value or "").upper())


def _bank_control_payment_operation_match(order_identity: Mapping[str, Any], normalized: Mapping[str, Any]) -> dict[str, Any]:
    operations = [dict(item) for item in normalized.get("payment_operations") or [] if isinstance(item, Mapping)]
    reasons: list[str] = []
    warnings: list[str] = []
    empty_result = {
        "payment_operation_match_status": ORDER_MATCH_STATUS_NEEDS_REVIEW,
        "payment_operation_match_reasons": reasons,
        "payment_operation_match_warnings": warnings,
        "matched_payment_operation": {},
        "matched_payment_operation_row_index": None,
        "matched_payment_operation_date": "",
        "matched_payment_operation_amount": None,
        "matched_payment_operation_currency": "",
    }
    order_amount = _parse_decimal(order_identity.get("invoice_amount"))
    order_currency = _currency_match_key(order_identity.get("currency"))
    if not operations:
        warnings.append("Не удалось проверить ВБК по invoice: платёжные строки Section II не распознаны.")
        return empty_result
    if order_amount is None or order_amount <= 0:
        warnings.append("Не удалось проверить ВБК по invoice: в заказе нет положительной суммы invoice.")
        return empty_result
    if not order_currency:
        warnings.append("Не удалось проверить ВБК по invoice: в заказе не указана валюта invoice.")
        return empty_result

    candidates: list[tuple[int, int, dict[str, Any], list[str]]] = []
    amount_matches_wrong_currency = False
    currency_matches_wrong_amount = False
    for operation in operations:
        operation_amount = _parse_decimal(operation.get("payment_amount"))
        operation_currency = _currency_match_key(operation.get("payment_currency_code") or operation.get("contract_currency_code"))
        amount_matches = _money_amount_matches(order_amount, operation_amount)
        currency_matches = bool(operation_currency and operation_currency == order_currency)
        if amount_matches and not currency_matches:
            amount_matches_wrong_currency = True
        if currency_matches and not amount_matches:
            currency_matches_wrong_amount = True
        if not amount_matches or not currency_matches:
            continue
        score, distance, support_reasons = _bank_control_payment_operation_score(operation, order_identity)
        candidates.append((score, distance, operation, support_reasons))

    if not candidates:
        currency_label = str(order_identity.get("currency") or "").upper()
        warnings.append(
            "В ВБК нет платёжной строки, совпадающей с invoice "
            f"{_decimal_to_display(order_amount)} {currency_label}."
        )
        if amount_matches_wrong_currency:
            warnings.append("В ВБК есть строка с такой суммой, но валюта не совпадает с invoice.")
        elif currency_matches_wrong_amount:
            warnings.append("В ВБК есть строки в валюте invoice, но суммы не совпадают.")
        return empty_result

    candidates.sort(key=lambda item: (-item[0], item[1], _int_or_none(item[2].get("row_index")) or 999999))
    best_score, _distance, best_operation, support = candidates[0]
    equally_good = [item for item in candidates if item[0] == best_score and item[1] == _distance]
    if len(equally_good) > 1:
        warnings.append("В ВБК найдено несколько платёжных строк с одинаково сильным совпадением invoice; требуется проверка.")
        status = ORDER_MATCH_STATUS_NEEDS_REVIEW
    else:
        status = ORDER_MATCH_STATUS_MATCHED
    amount_display = _decimal_to_display(_parse_decimal(best_operation.get("payment_amount")))
    currency_display = _bank_control_operation_currency_display(best_operation)
    row_index = _int_or_none(best_operation.get("row_index"))
    reasons.append(
        "Платёжная строка ВБК совпадает с invoice: "
        f"строка {row_index}, {amount_display} {currency_display}."
    )
    reasons.extend(support)
    return {
        "payment_operation_match_status": status,
        "payment_operation_match_reasons": _dedupe_strings(reasons),
        "payment_operation_match_warnings": _dedupe_strings(warnings),
        "matched_payment_operation": dict(best_operation),
        "matched_payment_operation_row_index": row_index,
        "matched_payment_operation_date": str(best_operation.get("operation_date") or ""),
        "matched_payment_operation_amount": _decimal_to_float(_parse_decimal(best_operation.get("payment_amount"))),
        "matched_payment_operation_currency": currency_display,
    }


def _bank_control_payment_operation_score(operation: Mapping[str, Any], order_identity: Mapping[str, Any]) -> tuple[int, int, list[str]]:
    score = 100
    reasons: list[str] = []
    if str(operation.get("payment_direction") or "") == "2":
        score += 5
        reasons.append("Направление платежа ВБК: 2.")
    if str(operation.get("operation_type_code") or "") == "11100":
        score += 5
        reasons.append("Код операции ВБК: 11100.")
    distance = 999999
    invoice_date = _optional_iso_date(order_identity.get("invoice_date"))
    operation_date = _optional_iso_date(operation.get("operation_date"))
    if invoice_date and operation_date:
        try:
            delta_days = (date.fromisoformat(operation_date) - date.fromisoformat(invoice_date)).days
            distance = abs(delta_days)
            if delta_days >= 0:
                score += max(0, 30 - min(delta_days, 30))
                reasons.append("Дата операции ВБК не раньше даты invoice.")
        except ValueError:
            pass
    return score, distance, reasons


def _money_amount_matches(left: Decimal | None, right: Decimal | None) -> bool:
    if left is None or right is None or left <= 0 or right <= 0:
        return False
    tolerance = max(Decimal("0.01"), left.copy_abs() * Decimal("0.001"))
    return abs(left - right) <= tolerance


def _currency_match_key(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if not raw:
        return ""
    if raw == "156" or "CNY" in raw or "RMB" in raw or "ЮАН" in raw or "YUAN" in raw:
        return "CNY"
    if raw == "643" or raw in {"RUB", "RUR"} or "РУБ" in raw:
        return "RUB"
    if raw == "840" or "USD" in raw or "ДОЛЛ" in raw:
        return "USD"
    return raw


def _bank_control_operation_currency_display(operation: Mapping[str, Any]) -> str:
    code = str(operation.get("payment_currency_code") or operation.get("contract_currency_code") or "")
    key = _currency_match_key(code)
    if key and code and key != code:
        return f"{key}/{code}"
    return key or code


def _compact_spaced_code(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _compact_spaced_date(value: Any) -> str:
    return re.sub(r"(?<=\d)\s+(?=\d)", "", str(value or ""))


def _clean_multiline_value(value: Any) -> str:
    lines = [line for line in _text_to_lines(str(value or "")) if not re.fullmatch(r"\d{1,3}", line)]
    return _clean_value(" ".join(lines))


def _join_parts(*values: Any) -> str:
    return _clean_value(" ".join(str(value or "").strip() for value in values if str(value or "").strip()))


def _extract_quote_amounts(text: str) -> dict[str, Decimal | str | None]:
    values: dict[str, Decimal | str | None] = {}
    label_patterns = {
        EXPENSE_CATEGORY_DELIVERY: r"Стоимость доставки[^\n\r]*?([\d .,]+)\s*USD",
        EXPENSE_CATEGORY_CUSTOMS_PAYMENTS: r"Таможенные платежи и сборы[^\n\r]*?([\d .,]+)\s*USD",
        EXPENSE_CATEGORY_ECOLOGICAL_FEE: r"Экологический сбор[^\n\r]*?([\d .,]+)\s*USD",
        EXPENSE_CATEGORY_BROKERAGE: r"Брокерские услуги[^\n\r]*?([\d .,]+)\s*USD",
        EXPENSE_CATEGORY_COMPANY_COMMISSION: r"Комиссия компании[^\n\r]*?([\d .,]+)\s*USD",
        EXPENSE_CATEGORY_INSURANCE: r"Страх[^\n\r]*?([\d .,]+)\s*USD",
        EXPENSE_CATEGORY_PERMISSION_DOCS: r"Оформление разрешительной документации[^\n\r]*?([\d .,]+)\s*USD",
    }
    for key, pattern in label_patterns.items():
        match = _first_match(text, pattern, flags=re.I)
        if match:
            values[key] = _parse_decimal(match)
    labeled = _extract_quote_labeled_cost_rows(text)
    for key, labeled_value in labeled.items():
        current_value = _parse_decimal(values.get(key))
        if labeled_value is not None and current_value is None:
            values[key] = labeled_value
    total = _extract_quote_total_usd(text)
    numbered = _extract_quote_numbered_cost_column(text, total)
    numbered_is_usable = _quote_numbered_amounts_are_usable(numbered, total)
    for number, key in QUOTE_AMOUNT_CATEGORY_BY_ROW.items():
        numbered_value = numbered.get(number)
        current_value = _parse_decimal(values.get(key))
        should_replace = current_value is None
        if key in QUOTE_REQUIRED_AMOUNT_CATEGORIES and total is not None and total > 0 and current_value == 0:
            should_replace = True
        if key in QUOTE_CORE_AMOUNT_CATEGORIES and numbered_is_usable and numbered_value is not None and current_value != numbered_value:
            should_replace = True
        if numbered_value is not None and should_replace:
            values[key] = numbered_value
    values[EXPENSE_CATEGORY_PERMISSION_DOCS] = values.get(EXPENSE_CATEGORY_PERMISSION_DOCS)
    if values[EXPENSE_CATEGORY_PERMISSION_DOCS] is None:
        values[EXPENSE_CATEGORY_PERMISSION_DOCS] = _parse_decimal(
            _first_match(text, r"Оформление разрешительной документации\s+([\d .,]+)")
        )
    values[EXPENSE_CATEGORY_PACKAGING] = _parse_decimal(_first_match(text, r"Стоимость дополнительной упаковки\s+([\d .,]+)\s*USD"))
    values[EXPENSE_CATEGORY_EXPORT_DOCS] = _extract_quote_export_docs_range(text)
    if total is not None:
        values["total_quote_usd"] = total
    return values


def _extract_quote_total_usd(text: str) -> Decimal | None:
    explicit_totals: list[Decimal] = []
    for match in re.finditer(r"ИТОГО:\s*(?:\n|\s)*([\d .,]+)\s*USD", text, flags=re.I):
        value = _parse_decimal(match.group(1))
        if value is not None and value > 0:
            explicit_totals.append(value)
    if explicit_totals:
        return max(explicit_totals)
    commercial_index = text.find("Коммерческое предложение")
    top = text[:commercial_index] if commercial_index > 0 else text[:900]
    candidates: list[Decimal] = []
    for match in re.finditer(r"(?m)^\s*([\d .,]+)\s*USD\s*$", top):
        value = _parse_decimal(match.group(1))
        if value is not None and value > 0:
            candidates.append(value)
    return max(candidates) if candidates else None


def _extract_quote_numbered_cost_column(text: str, total_quote_usd: Decimal | None) -> dict[int, Decimal]:
    regions = _quote_amount_regions(text)
    for region in regions:
        direct = _extract_numbered_amount_pairs(region)
        if _quote_numbered_amounts_are_usable(direct, total_quote_usd):
            return direct
    for region in regions:
        sequence = _extract_amount_sequence_by_total(region, total_quote_usd)
        if _quote_numbered_amounts_are_usable(sequence, total_quote_usd):
            return sequence
    best: dict[int, Decimal] = {}
    for region in regions:
        direct = _extract_numbered_amount_pairs(region)
        if len(direct) > len(best):
            best = direct
    return best


def _quote_amount_regions(text: str) -> list[str]:
    regions: list[str] = []
    commercial_index = text.find("Коммерческое предложение")
    if commercial_index > 0:
        regions.append(text[:commercial_index])
    start = text.find("Предварительный расчет стоимости")
    if start < 0:
        start = text.find("Предварительный расч")
    if start >= 0:
        end = text.find("Дополнительные услуги", start)
        if end < 0:
            end = start + 2000
        regions.append(text[start:end])
    regions.append(text[:1200])
    deduped: list[str] = []
    for region in regions:
        cleaned = str(region or "").strip()
        if cleaned and cleaned not in deduped:
            deduped.append(cleaned)
    return deduped


def _extract_numbered_amount_pairs(text: str) -> dict[int, Decimal]:
    values: dict[int, Decimal] = {}
    lines = _text_to_lines(text)
    for index, line in enumerate(lines):
        match = re.match(r"^([1-6])[\s.)]+([0-9][\d .,\u00a0\u202f]*)(?:\s*USD)?$", line, flags=re.I)
        if match:
            amount = _parse_decimal(match.group(2))
            if amount is not None:
                values[int(match.group(1))] = amount
                continue
        table_row = re.match(
            r"^([1-6])\s+(?=.*[A-Za-zА-Яа-я]).+?\s+([0-9][\d .,\u00a0\u202f]*)(?:\s*USD)?$",
            line,
            flags=re.I,
        )
        if table_row:
            amount = _parse_decimal(table_row.group(2))
            if amount is not None:
                values[int(table_row.group(1))] = amount
                continue
        number_only = re.match(r"^([1-6])$", line)
        if not number_only or index + 1 >= len(lines):
            continue
        next_amount = _parse_decimal(lines[index + 1])
        if next_amount is None:
            continue
        if next_amount <= 6 and index + 2 < len(lines) and re.match(r"^[1-6]$", lines[index + 1]):
            continue
        values[int(number_only.group(1))] = next_amount
    return values


def _extract_amount_sequence_by_total(text: str, total_quote_usd: Decimal | None) -> dict[int, Decimal]:
    if total_quote_usd is None or total_quote_usd <= 0:
        return {}
    numbers: list[Decimal] = []
    for line in _text_to_lines(text):
        if re.search(r"[A-Za-zА-Яа-я]", line) and "USD" not in line.upper():
            continue
        if not re.match(r"^[\d .,\u00a0\u202f]+(?:\s*USD)?$", line, flags=re.I):
            continue
        value = _parse_decimal(line)
        if value is None:
            continue
        numbers.append(value)
    for index in range(0, max(0, len(numbers) - 5)):
        window = numbers[index : index + 6]
        if len(window) < 6:
            continue
        if abs(sum(window, Decimal("0")) - total_quote_usd) <= Decimal("0.01"):
            return {number: window[number - 1] for number in range(1, 7)}
    return {}


def _quote_numbered_amounts_are_usable(values: Mapping[int, Decimal], total_quote_usd: Decimal | None) -> bool:
    if not all(number in values for number in range(1, 7)):
        return False
    if values.get(1) is None or values.get(2) is None:
        return False
    if total_quote_usd is None:
        return True
    amount_sum = sum((values.get(number) or Decimal("0")) for number in range(1, 7))
    return abs(amount_sum - total_quote_usd) <= Decimal("0.01")


def _extract_quote_labeled_cost_rows(text: str) -> dict[str, Decimal]:
    values: dict[str, Decimal] = {}
    for line in _text_to_lines(text):
        for category, labels in QUOTE_AMOUNT_LABELS:
            if category in values:
                continue
            amount = _extract_amount_after_any_label(line, labels)
            if amount is not None:
                values[category] = amount
                break
    return values


def _extract_amount_after_any_label(line: str, labels: tuple[str, ...]) -> Decimal | None:
    cleaned = _clean_value(line)
    for label in labels:
        match = re.search(re.escape(label), cleaned, flags=re.I)
        if not match:
            continue
        tail = cleaned[match.end() :]
        numbers = re.findall(r"\d[\d \u00a0\u202f]*(?:[,.]\d+)?", tail)
        if not numbers:
            return None
        return _parse_decimal(numbers[-1])
    return None


def _extract_quote_export_docs_range(text: str) -> str | None:
    patterns = (
        r"Стоимость оформления экспортных документов\s+([\d .,]+)\s*[-–]\s*([\d .,]+)\s*USD",
        r"([\d .,]+)\s*[-–]\s*([\d .,]+)\s*USD[^\n\r]{0,220}\n\s*(?:\d+\s+)?Стоимость оформления экспортных документов",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I)
        if not match:
            continue
        left = _parse_decimal(match.group(1))
        right = _parse_decimal(match.group(2))
        if left is not None and right is not None:
            return f"{_decimal_to_display(left)}-{_decimal_to_display(right)}"
    return None


def _missing_required_quote_amounts(
    amounts: Mapping[str, Decimal | str | None],
    total_quote_usd: Decimal | None,
) -> list[str]:
    missing: list[str] = []
    for key in QUOTE_REQUIRED_AMOUNT_CATEGORIES:
        value = _parse_decimal(amounts.get(key))
        if value is None:
            missing.append(key)
            continue
        if total_quote_usd is not None and total_quote_usd > 0 and value <= 0:
            missing.append(key)
    return missing


def _extract_invoice_route(text: str) -> str:
    match = re.search(r"маршруту\s+г\.\s*([^\n\r-]+?)\s*-\s*(?:\n\s*)?г\.\s*([^\n\r,]+)", text, flags=re.I)
    if not match:
        return ""
    return f"{_clean_value(match.group(1))} -> {_clean_value(match.group(2))}"


def _extract_contract_ref(text: str) -> str:
    match = re.search(r"(ДОГОВОР\s+ТРАНСПОРТНОЙ\s+ЭКСПЕДИЦИИ\s+№\s*[A-Za-zА-Яа-я0-9-]+\s+от\s+\d{1,2}\.\d{1,2}\.\d{4})", text, flags=re.I)
    if not match:
        return ""
    value = _clean_value(match.group(1))
    value = re.sub(r"^ДОГОВОР", "договор", value, flags=re.I)
    value = re.sub(r"ТРАНСПОРТНОЙ ЭКСПЕДИЦИИ", "транспортной экспедиции", value, flags=re.I)
    return value


def _extract_invoice_vat(text: str) -> tuple[Decimal | None, Decimal | None]:
    match = re.search(r"В том числе НДС\s*([\d .,]+)%:\s*([\d .,]+)", text, flags=re.I)
    if match:
        return _parse_decimal(match.group(1)), _parse_decimal(match.group(2))
    zero = re.search(r"НДС\s*0%\s*[-—]?", text, flags=re.I)
    if zero:
        return Decimal("0"), Decimal("0")
    return None, None


def _extract_customs_goods_places(text: str) -> tuple[int | None, int | None]:
    match = re.search(r"\n\s*(\d{1,3})\s+(\d{1,5})\s*\n\s*СМ\.\s*ГРАФУ\s+14\s+ДТ", text, flags=re.I)
    if match:
        return _int_or_none(match.group(1)), _int_or_none(match.group(2))
    match = re.search(r"Всего т-ов\s+6 Всего мест.*?\n\s*(\d{1,3})\s+(\d{1,5})", text, flags=re.I | re.S)
    if match:
        return _int_or_none(match.group(1)), _int_or_none(match.group(2))
    return None, None


def _extract_customs_item_weights(text: str) -> tuple[Decimal | None, Decimal | None, int]:
    lines = _text_to_lines(text)
    gross_values: list[Decimal] = []
    net_values: list[Decimal] = []
    for index, line in enumerate(lines):
        if not re.match(r"^\d{1,3}\s+\d{10}\s+", line):
            continue
        gross_weight, net_weight = _extract_standard_customs_item_weights(lines[index + 1 : index + 7])
        if gross_weight is not None:
            gross_values.append(gross_weight)
        if net_weight is not None:
            net_values.append(net_weight)
    return _sum_decimal(gross_values), _sum_decimal(net_values), len(gross_values)


def _extract_standard_customs_item_weights(lines: Iterable[str]) -> tuple[Decimal | None, Decimal | None]:
    """Return only explicit box 35/38 weights from one bounded standard-DT item block."""

    gross_weight: Decimal | None = None
    net_weight: Decimal | None = None
    for nearby in lines:
        if gross_weight is None:
            gross_match = re.match(r"^CN\s+([0-9][\d .,]*)\s+", nearby, flags=re.I)
            if gross_match:
                gross_weight = _parse_decimal(gross_match.group(1))
                continue
        if net_weight is None:
            net_match = re.match(r"^\d{4}\s+\d{3}\s+([0-9][\d .,]*)\s*$", nearby)
            if net_match:
                net_weight = _parse_decimal(net_match.group(1))
    return gross_weight, net_weight


def _extract_customs_invoice_currency(text: str) -> tuple[str, Decimal | None, Decimal | None]:
    match = re.search(r"\b(CNY)\s+([\d .,]+)\s+([\d .,]+)\s+010\b", text)
    if not match:
        return "", None, None
    return match.group(1), _parse_decimal(match.group(2)), _parse_decimal(match.group(3))


def _extract_customs_total_payments(
    text: str,
    customs_fee: Decimal | None,
    import_duty: Decimal | None,
    import_vat: Decimal | None,
) -> Decimal | None:
    match = re.search(r"5010-[\d .,]+-643-[0-9]+\s*\n\s*([\d .,]+)", text)
    if match:
        value = _parse_decimal(match.group(1))
        if value is not None:
            return value
    values = [item for item in (customs_fee, import_duty, import_vat) if item is not None]
    return sum(values, Decimal("0")) if values else None


def _extract_customs_linked_references(text: str) -> dict[str, Any]:
    refs: dict[str, Any] = {}
    invoice = re.search(r"04031/0\s+([0-9]+)\s+от\s+(\d{1,2}\.\d{1,2}\.\d{4})", text, flags=re.I)
    if invoice:
        refs["invoice_account"] = {"number": invoice.group(1), "date": _parse_date(invoice.group(2))}
    contract = re.search(r"04033/0\s+([A-Za-zА-Яа-я0-9-]+)\s+от\s+(\d{1,2}\.\d{1,2}\.\d{4})", text, flags=re.I)
    if contract:
        refs["contract"] = {"number": contract.group(1), "date": _parse_date(contract.group(2))}
    cmr = re.search(r"\b(457-ORE-002)\s+ОТ\s+(\d{1,2}\.\d{1,2}\.\d{4})", text, flags=re.I)
    if cmr:
        refs["CMR"] = {"number": cmr.group(1), "date": _parse_date(cmr.group(2))}
    return refs


def _estimate_bank_rate_on_quote_date(
    *,
    quote_doc: Mapping[str, Any],
    invoice_docs: list[Mapping[str, Any]],
    invoice_fact_rub: Decimal | None,
    linked_quote_usd_component: Decimal | None,
    quote_base_status: str = "",
) -> Decimal | None:
    if quote_doc and invoice_docs and quote_base_status and quote_base_status != "parsed":
        return None
    if not quote_doc or not invoice_docs or not invoice_fact_rub or not linked_quote_usd_component:
        return None
    if linked_quote_usd_component == 0:
        return None
    invoice_doc = _invoice_doc_for_rate(invoice_docs)
    cbr_invoice_rate = _parse_decimal(invoice_doc.get("cbr_usd_rate_value"))
    quote_cbr_rate = _parse_decimal(quote_doc.get("cbr_usd_rate_value"))
    if cbr_invoice_rate is None or quote_cbr_rate is None:
        return None
    implied_rate = _safe_div(invoice_fact_rub, linked_quote_usd_component)
    spread_pct = _safe_div(implied_rate, cbr_invoice_rate)
    return quote_cbr_rate * spread_pct if spread_pct is not None else None


def _build_rate_summary(
    *,
    quote_doc: Mapping[str, Any],
    invoice_docs: list[Mapping[str, Any]],
    invoice_fact_rub: Decimal | None,
    linked_quote_usd_component: Decimal | None,
    quote_base_status: str = "",
) -> dict[str, Any]:
    warnings: list[str] = []
    if quote_doc and invoice_docs and quote_base_status and quote_base_status != "parsed":
        return {
            "status": "needs_review",
            "quote_base_status": quote_base_status,
            "warnings": ["Linked quote USD component is incomplete; rate comparison is not calculated"],
        }
    if not quote_doc or not invoice_docs or not invoice_fact_rub or not linked_quote_usd_component:
        return {
            "status": "not_available",
            "warnings": warnings,
        }
    if linked_quote_usd_component == 0:
        return {"status": "not_available", "warnings": ["Linked quote USD component is zero"]}
    invoice_doc = _invoice_doc_for_rate(invoice_docs)
    cbr_invoice_rate = _parse_decimal(invoice_doc.get("cbr_usd_rate_value"))
    quote_cbr_rate = _parse_decimal(quote_doc.get("cbr_usd_rate_value"))
    if cbr_invoice_rate is None or quote_cbr_rate is None:
        return {"status": "rate_pending", "warnings": ["CBR rate is missing for quote or invoice date"]}
    if len({doc.get("document_date") for doc in invoice_docs if doc.get("document_date")}) > 1:
        warnings.append("Multiple invoice dates loaded; rate comparison uses the largest invoice/latest invoice date as MVP benchmark")
    implied_rate = _safe_div(invoice_fact_rub, linked_quote_usd_component)
    spread_pct = _safe_div(implied_rate, cbr_invoice_rate)
    estimated_bank_rate = quote_cbr_rate * spread_pct if spread_pct is not None else None
    quote_rub_equivalent = linked_quote_usd_component * estimated_bank_rate if estimated_bank_rate is not None else None
    delta_rub = invoice_fact_rub - quote_rub_equivalent if quote_rub_equivalent is not None else None
    absolute_spread = implied_rate - cbr_invoice_rate if implied_rate is not None else None
    relative_spread_pct = _safe_div(implied_rate, cbr_invoice_rate)
    if relative_spread_pct is not None:
        relative_spread_pct -= Decimal("1")
    sanity = _quote_rate_sanity(
        implied_rate=implied_rate,
        estimated_bank_rate=estimated_bank_rate,
        cbr_invoice_rate=cbr_invoice_rate,
        quote_cbr_rate=quote_cbr_rate,
    )
    if sanity["status"] != "ok":
        warnings.extend(_string_list(sanity.get("warnings")))
        return {
            "status": "needs_review",
            "rate_sanity_status": sanity["status"],
            "rate_sanity_reason": sanity.get("reason") or "",
            "rate_sanity": sanity,
            "linked_quote_usd_component": _decimal_to_float(linked_quote_usd_component),
            "linked_quote_line_categories": [
                EXPENSE_CATEGORY_DELIVERY,
                EXPENSE_CATEGORY_BROKERAGE,
                EXPENSE_CATEGORY_COMPANY_COMMISSION,
                EXPENSE_CATEGORY_INSURANCE,
            ],
            "invoice_amount_rub": _decimal_to_float(invoice_fact_rub),
            "invoice_rate_requested_date": invoice_doc.get("cbr_usd_rate_requested_date") or invoice_doc.get("document_date") or "",
            "invoice_rate_effective_date": invoice_doc.get("cbr_usd_rate_effective_date") or "",
            "cbr_usd_rate_on_invoice_date": _decimal_to_float(cbr_invoice_rate),
            "implied_rate": None,
            "absolute_spread": None,
            "relative_spread_pct": None,
            "spread_pct": None,
            "quote_rate_requested_date": quote_doc.get("cbr_usd_rate_requested_date") or quote_doc.get("document_date") or "",
            "quote_rate_effective_date": quote_doc.get("cbr_usd_rate_effective_date") or "",
            "cbr_usd_rate_on_quote_date": _decimal_to_float(quote_cbr_rate),
            "estimated_bank_rate_on_quote_date": None,
            "quote_rub_equivalent": None,
            "delta_rub": None,
            "rejected_implied_rate": _decimal_to_float(implied_rate),
            "rejected_estimated_bank_rate_on_quote_date": _decimal_to_float(estimated_bank_rate),
            "bank_rate_label": "расчётный курс по правилу КП",
            "warnings": _dedupe_strings(warnings),
        }
    return {
        "status": "needs_review",
        "rate_sanity_status": "ok",
        "rate_sanity_reason": "",
        "rate_sanity": sanity,
        "linked_quote_usd_component": _decimal_to_float(linked_quote_usd_component),
        "linked_quote_line_categories": [
            EXPENSE_CATEGORY_DELIVERY,
            EXPENSE_CATEGORY_BROKERAGE,
            EXPENSE_CATEGORY_COMPANY_COMMISSION,
            EXPENSE_CATEGORY_INSURANCE,
        ],
        "invoice_amount_rub": _decimal_to_float(invoice_fact_rub),
        "invoice_rate_requested_date": invoice_doc.get("cbr_usd_rate_requested_date") or invoice_doc.get("document_date") or "",
        "invoice_rate_effective_date": invoice_doc.get("cbr_usd_rate_effective_date") or "",
        "cbr_usd_rate_on_invoice_date": _decimal_to_float(cbr_invoice_rate),
        "implied_rate": _decimal_to_float(implied_rate),
        "absolute_spread": _decimal_to_float(absolute_spread),
        "relative_spread_pct": _decimal_to_float(relative_spread_pct),
        "spread_pct": _decimal_to_float(spread_pct),
        "quote_rate_requested_date": quote_doc.get("cbr_usd_rate_requested_date") or quote_doc.get("document_date") or "",
        "quote_rate_effective_date": quote_doc.get("cbr_usd_rate_effective_date") or "",
        "cbr_usd_rate_on_quote_date": _decimal_to_float(quote_cbr_rate),
        "estimated_bank_rate_on_quote_date": _decimal_to_float(estimated_bank_rate),
        "quote_rub_equivalent": _decimal_to_float(quote_rub_equivalent),
        "delta_rub": _decimal_to_float(delta_rub),
        "bank_rate_label": "расчётный курс по правилу КП",
        "warnings": warnings,
    }


def _quote_rate_sanity(
    *,
    implied_rate: Decimal | None,
    estimated_bank_rate: Decimal | None,
    cbr_invoice_rate: Decimal | None,
    quote_cbr_rate: Decimal | None,
) -> dict[str, Any]:
    checks = [
        ("implied_rate", implied_rate, cbr_invoice_rate),
        ("estimated_bank_rate_on_quote_date", estimated_bank_rate, quote_cbr_rate),
    ]
    for field_name, value, cbr_rate in checks:
        if value is None or cbr_rate is None or cbr_rate <= 0:
            return {
                "status": "not_available",
                "reason": f"{field_name}_missing",
                "warnings": ["Расчётный курс КП не рассчитан: недостаточно данных для проверки курса."],
            }
        ratio = _safe_div(value, cbr_rate)
        if (
            value < QUOTE_RATE_SANITY_MIN_ABSOLUTE
            or value > QUOTE_RATE_SANITY_MAX_ABSOLUTE
            or ratio is None
            or ratio < QUOTE_RATE_SANITY_MIN_RATIO
            or ratio > QUOTE_RATE_SANITY_MAX_RATIO
        ):
            return {
                "status": "rejected",
                "reason": f"{field_name}_outside_cbr_sanity_band",
                "field": field_name,
                "value": _decimal_to_float(value),
                "cbr_rate": _decimal_to_float(cbr_rate),
                "ratio_to_cbr": _decimal_to_float(ratio),
                "min_ratio": _decimal_to_float(QUOTE_RATE_SANITY_MIN_RATIO),
                "max_ratio": _decimal_to_float(QUOTE_RATE_SANITY_MAX_RATIO),
                "min_absolute": _decimal_to_float(QUOTE_RATE_SANITY_MIN_ABSOLUTE),
                "max_absolute": _decimal_to_float(QUOTE_RATE_SANITY_MAX_ABSOLUTE),
                "warnings": [
                    "Расчётный курс КП требует проверки: "
                    f"{field_name}={_decimal_to_display(value)} радикально отличается от CBR "
                    f"{_decimal_to_display(cbr_rate)}; рублёвые КП-метрики скрыты."
                ],
            }
    return {
        "status": "ok",
        "reason": "",
        "min_ratio": _decimal_to_float(QUOTE_RATE_SANITY_MIN_RATIO),
        "max_ratio": _decimal_to_float(QUOTE_RATE_SANITY_MAX_RATIO),
        "min_absolute": _decimal_to_float(QUOTE_RATE_SANITY_MIN_ABSOLUTE),
        "max_absolute": _decimal_to_float(QUOTE_RATE_SANITY_MAX_ABSOLUTE),
        "warnings": [],
    }


def _invoice_doc_for_rate(invoice_docs: list[Mapping[str, Any]]) -> Mapping[str, Any]:
    return sorted(
        invoice_docs,
        key=lambda item: (
            _parse_decimal(item.get("total_amount_rub")) or Decimal("0"),
            str(item.get("document_date") or ""),
        ),
        reverse=True,
    )[0]


def _line_document_type(line: Mapping[str, Any], documents: list[Mapping[str, Any]]) -> str:
    document_id = str(line.get("financial_document_id") or "")
    for document in documents:
        if str(document.get("document_id") or "") == document_id:
            return str(document.get("document_type") or "")
    return ""


def _factual_supply_expenses_rub(documents: list[Mapping[str, Any]], expense_lines: list[Mapping[str, Any]]) -> Decimal | None:
    amounts = [
        amount
        for line in expense_lines
        if (amount := _factual_supply_expense_line_amount(line, documents)) is not None
    ]
    if not amounts:
        return None
    return sum(amounts, Decimal("0"))


def _factual_supply_expense_line_amount(line: Mapping[str, Any], documents: list[Mapping[str, Any]]) -> Decimal | None:
    document_type = _line_document_type(line, documents)
    if document_type == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE:
        return _parse_decimal(line.get("amount_rub"))
    if document_type == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION and bool(line.get("included_in_customs_total")):
        return _parse_decimal(line.get("amount_rub"))
    return None


def _build_exact_cost_summary(
    *,
    shipment_header: Mapping[str, Any],
    expense_lines: list[Mapping[str, Any]],
    documents: list[Mapping[str, Any]],
    factual_supply_expenses_rub: Decimal | None,
    total_units: Decimal | None,
) -> dict[str, Any]:
    blockers: list[str] = []
    warnings: list[str] = []
    payment_cost = _positive_decimal(shipment_header.get("cny_payment_currency_rub_cost"))
    cny_status = str(shipment_header.get("cny_calculation_status") or "").strip()
    if payment_cost is None:
        blockers.append(cny_status or EXACT_COST_STATUS_CNY_PAYMENT_PENDING)
    if total_units is None or total_units <= 0:
        blockers.append(EXACT_COST_STATUS_QUANTITY_MISSING)
    direct_rub_fees = _confirmed_bank_fee_rub_expenses(expense_lines, documents)
    cny_fee_lines = _confirmed_cny_fee_expenses(expense_lines, documents)
    cny_fee_rub = _positive_decimal(shipment_header.get("cny_bank_fee_rub")) if cny_fee_lines else Decimal("0")
    if cny_fee_lines and (cny_status != "ok" or cny_fee_rub is None):
        blockers.append(EXACT_COST_STATUS_CNY_LEDGER_MISSING)
    bank_fees_rub = direct_rub_fees + (cny_fee_rub or Decimal("0"))
    fact_expenses = factual_supply_expenses_rub if factual_supply_expenses_rub is not None else Decimal("0")
    total = payment_cost + bank_fees_rub + fact_expenses if payment_cost is not None and not blockers else None
    per_unit = _safe_div(total, total_units)
    status = EXACT_COST_STATUS_OK if total is not None and per_unit is not None and not blockers else EXACT_COST_STATUS_UNAVAILABLE
    if cny_status and cny_status != "ok":
        warnings.append(f"CNY ledger status: {cny_status}")
    return {
        "exact_bank_fees_rub": _decimal_to_float(bank_fees_rub if bank_fees_rub > 0 else Decimal("0")),
        "exact_currency_payment_cost_rub": _decimal_to_float(payment_cost),
        "exact_landed_cost_total_rub": _decimal_to_float(total),
        "exact_landed_cost_per_unit_rub": _decimal_to_float(per_unit),
        "exact_cost_status": status,
        "exact_cost_blockers": _dedupe_strings(blockers),
        "exact_cost_warnings": _dedupe_strings(warnings),
    }


def _confirmed_bank_fee_rub_expenses(expense_lines: list[Mapping[str, Any]], documents: list[Mapping[str, Any]]) -> Decimal:
    return _sum_decimal(
        line.get("amount_rub")
        for line in expense_lines
        if _line_document_type(line, documents) == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
        and str(line.get("category") or "") in BANK_FEE_CATEGORIES
        and str(line.get("currency") or "").upper() == "RUB"
    ) or Decimal("0")


def _confirmed_cny_fee_expenses(expense_lines: list[Mapping[str, Any]], documents: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        line
        for line in expense_lines
        if _line_document_type(line, documents) == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT
        and str(line.get("category") or "") in BANK_FEE_CATEGORIES
        and str(line.get("currency") or "").upper() == "CNY"
    ]

def _apply_usd_rate_to_parse(
    normalized: dict[str, Any],
    expense_lines: list[dict[str, Any]],
    rate_value: Decimal | None,
) -> None:
    if rate_value is None:
        return
    if normalized.get("document_type") == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE:
        total = _parse_decimal(normalized.get("total_amount"))
        if total is not None:
            normalized["total_amount_rub"] = _decimal_to_float(total * rate_value)
        for line in expense_lines:
            if line.get("currency") != "USD":
                continue
            amount = _parse_decimal(line.get("amount"))
            if amount is not None:
                line["amount_rub"] = _decimal_to_float(amount * rate_value)


def _parse_status_for_payload(
    parsed: Mapping[str, Any],
    warnings: list[str],
    errors: list[str],
    rate_result: UsdRateResult | None,
) -> str:
    if errors:
        return FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR
    normalized = parsed.get("normalized_parse") if isinstance(parsed.get("normalized_parse"), Mapping) else {}
    if not normalized or not normalized.get("document_type"):
        return FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR
    if rate_result is not None and rate_result.status != FX_RATE_STATUS_OK:
        return FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
    if (
        normalized.get("document_type") == FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE
        and normalized.get("quote_required_amounts_complete") is False
    ):
        missing = _string_list(normalized.get("quote_missing_required_amounts"))
        if missing:
            warning = "Quote parser did not find required amount(s): " + ", ".join(missing)
            if warning not in warnings:
                warnings.append(warning)
        return FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
    required_by_type = {
        FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE: ["quote_date", "total_amount"],
        FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE: ["invoice_number", "invoice_date", "amount_rub"],
        FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION: ["declaration_number", "total_customs_payments_rub"],
        FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT: [
            "unique_contract_registration_number",
            "document_date",
            "resident_name",
            "non_resident_vendor",
            "contract_number",
            "contract_date",
            "payment_operations",
        ],
        FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION: [
            "transfer_application_number",
            "document_date",
            "currency",
            "transfer_amount",
            "ordering_customer",
            "beneficiary_customer",
            "beneficiary_account",
            "payment_details",
            "contract_number",
            "contract_date",
        ],
        FINANCIAL_DOCUMENT_TYPE_PACKING_LIST: [
            "document_title",
            "total_cartons",
            "total_quantity",
            "total_gross_weight_kg",
            "total_volume_m3",
        ],
    }
    missing = [key for key in required_by_type.get(str(normalized.get("document_type") or ""), []) if not normalized.get(key)]
    if missing:
        warnings.append("Parser needs review: missing " + ", ".join(missing))
        return FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
    return FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED


def _expense_line_for_storage(
    line: Mapping[str, Any],
    *,
    supplier_order_id: str,
    document_id: str,
    sort_order: int,
) -> dict[str, Any]:
    return {
        "line_id": str(line.get("line_id") or "fline_" + uuid4().hex),
        "financial_document_id": document_id,
        "supplier_order_id": supplier_order_id,
        "sort_order": sort_order,
        "category": line.get("category") or "",
        "stage": line.get("stage") or "",
        "description": line.get("description") or "",
        "amount": _decimal_to_float(_parse_decimal(line.get("amount"))),
        "currency": line.get("currency") or "",
        "amount_rub": _decimal_to_float(_parse_decimal(line.get("amount_rub"))),
        "vat_rate": _decimal_to_float(_parse_decimal(line.get("vat_rate"))),
        "vat_amount_rub": _decimal_to_float(_parse_decimal(line.get("vat_amount_rub"))),
        "included_in_logistics_efficiency": bool(line.get("included_in_logistics_efficiency")),
        "included_in_customs_total": bool(line.get("included_in_customs_total")),
        "status": line.get("status") or EXPENSE_LINE_STATUS_PARSED,
        "confidence": _decimal_to_float(_parse_decimal(line.get("confidence"))),
        "raw": dict(line.get("raw") or {}),
    }


def _bank_fee_expense_line_for_storage(
    row: Mapping[str, Any],
    *,
    supplier_order_id: str,
    document_id: str,
    sort_order: int,
) -> dict[str, Any]:
    row_id = str(row.get("row_id") or f"row_{sort_order}")
    currency = str(row.get("currency") or "").upper()
    amount = _parse_decimal(row.get("amount") or row.get("debit_cny") or row.get("debit_rub"))
    amount_rub = amount if currency == "RUB" else None
    category = str(row.get("fee_category") or EXPENSE_CATEGORY_OTHER_BANK_FEE)
    return {
        "line_id": f"fline_{document_id}_{row_id}".replace("-", "_")[:96],
        "financial_document_id": document_id,
        "supplier_order_id": supplier_order_id,
        "sort_order": sort_order,
        "category": category,
        "stage": "bank_fee",
        "description": str(row.get("payment_purpose") or _bank_fee_category_label(category) or "Банковская комиссия"),
        "amount": _decimal_to_float(amount),
        "currency": currency,
        "amount_rub": _decimal_to_float(amount_rub),
        "vat_rate": None,
        "vat_amount_rub": None,
        "included_in_logistics_efficiency": False,
        "included_in_customs_total": False,
        "status": EXPENSE_LINE_STATUS_PARSED,
        "confidence": _decimal_to_float(_fee_confidence_score(str(row.get("confidence") or ""))),
        "raw": {
            "source": "bank_fee_statement",
            "statement_row_id": row_id,
            "semantic_operation_id": str(
                row.get("semantic_operation_id") or ""
            ),
            "statement_operation_number": str(row.get("operation_number") or ""),
            "match_confidence": str(row.get("confidence") or ""),
            "match_reasons": _string_list(row.get("match_reasons")),
            "matched_anchor_document_id": str(row.get("matched_anchor_document_id") or ""),
            "matched_anchor_operation_number": str(row.get("matched_anchor_operation_number") or ""),
            "logical_fee_id": str(row.get("logical_fee_id") or ""),
            "logical_fee_atomic_count": int(
                row.get("logical_fee_atomic_count") or 1
            ),
            "logical_fee_reference": str(
                row.get("logical_fee_reference") or ""
            ),
            "vat_semantics": str(
                row.get("vat_semantics") or _bank_fee_vat_semantics(row)
            ),
            "original_currency": currency,
            "cny_ledger_natural_key": _bank_fee_cny_natural_key(document_id=document_id, row=row) if currency == "CNY" else "",
            "rub_equivalent_status": "cny_ledger_pending" if currency == "CNY" else "direct_rub",
            "row": dict(row),
        },
    }


def _fee_confidence_score(confidence: str) -> Decimal:
    return {
        BANK_FEE_CONFIDENCE_STRONG: Decimal("1"),
        BANK_FEE_CONFIDENCE_PROBABLE: Decimal("0.75"),
        BANK_FEE_CONFIDENCE_WEAK: Decimal("0.25"),
    }.get(confidence, Decimal("0"))


def _bank_fee_cny_natural_key(*, document_id: str, row: Mapping[str, Any]) -> str:
    semantic_operation_id = str(row.get("semantic_operation_id") or "").strip()
    if semantic_operation_id:
        return f"bank_fee_statement:{semantic_operation_id}"
    return f"bank_fee_statement:{document_id}:{str(row.get('row_id') or '')}"


def _confirmed_cny_fee_rows(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    document_id = str(document.get("document_id") or "")
    for line in document.get("expense_lines") or []:
        if str(line.get("currency") or "").upper() != "CNY":
            continue
        raw = dict(line.get("raw") or {})
        row = dict(raw.get("row") or {})
        if not row:
            continue
        row["financial_document_id"] = document_id
        row["expense_line_id"] = str(line.get("line_id") or "")
        row["cny_ledger_natural_key"] = raw.get("cny_ledger_natural_key") or _bank_fee_cny_natural_key(document_id=document_id, row=row)
        rows.append(row)
    return rows


def _expense_line(
    *,
    category: str,
    stage: str,
    description: str,
    amount: Any,
    currency: str,
    amount_rub: Any = None,
    vat_rate: Any = None,
    vat_amount_rub: Any = None,
    included_in_logistics_efficiency: bool = False,
    included_in_customs_total: bool = False,
    status: str = EXPENSE_LINE_STATUS_PARSED,
    confidence: float = 0.9,
    raw: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    parsed_amount = _parse_decimal(amount)
    parsed_amount_rub = _parse_decimal(amount_rub)
    return {
        "category": category,
        "stage": stage,
        "description": description,
        "amount": _decimal_to_float(parsed_amount),
        "currency": currency,
        "amount_rub": _decimal_to_float(parsed_amount_rub),
        "vat_rate": _decimal_to_float(_parse_decimal(vat_rate)),
        "vat_amount_rub": _decimal_to_float(_parse_decimal(vat_amount_rub)),
        "included_in_logistics_efficiency": included_in_logistics_efficiency,
        "included_in_customs_total": included_in_customs_total,
        "status": status,
        "confidence": confidence,
        "raw": dict(raw or {}),
    }


def _parsed_payload(
    *,
    normalized: Mapping[str, Any],
    expense_lines: list[Mapping[str, Any]],
    raw_parse: Mapping[str, Any],
    warnings: list[str],
    errors: list[str],
) -> dict[str, Any]:
    return {
        "parser_version": FINANCIAL_DOCUMENT_PARSER_VERSION,
        "normalized_parse": dict(normalized),
        "expense_lines": [dict(item) for item in expense_lines],
        "raw_parse": dict(raw_parse),
        "warnings": _dedupe_strings(warnings),
        "errors": _dedupe_strings(errors),
    }


def _extract_pdf_text_with_pdftotext(file_bytes: bytes) -> str:
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
            handle.write(file_bytes)
            temp_path = handle.name
        result = subprocess.run(
            ["pdftotext", "-layout", temp_path, "-"],
            capture_output=True,
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            return ""
        return result.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    finally:
        if temp_path:
            try:
                Path(temp_path).unlink()
            except OSError:
                pass


def _extract_pdf_text_with_pypdf(file_bytes: bytes, diagnostics: dict[str, Any]) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception as exc:
        diagnostics["pypdf_available"] = False
        diagnostics["pypdf_error"] = str(exc)
        return ""
    diagnostics["pypdf_available"] = True
    try:
        reader = PdfReader(BytesIO(file_bytes))
        pages: list[str] = []
        for index, page in enumerate(reader.pages):
            try:
                pages.append(page.extract_text() or "")
            except Exception as exc:
                diagnostics[f"pypdf_page_{index + 1}_error"] = str(exc)
        diagnostics["pypdf_page_count"] = len(reader.pages)
        return "\n".join(pages)
    except Exception as exc:
        diagnostics["pypdf_error"] = str(exc)
        return ""


def _extract_customs_annex_rows_from_layout_pages(page_texts: Iterable[str]) -> list[dict[str, Any]]:
    """Parse only explicit box-31 annex columns preserved by pypdf layout extraction."""

    rows: list[dict[str, Any]] = []
    column_labels = ("НАИМЕНОВАНИЕ", "ПРОИЗВОДИТЕЛЬ", "МАРКА", "МОДЕЛЬ", "КОЛ-ВО", "АРТИКУЛ")
    parent_marker = re.compile(
        r"\bТОВАР\s*(?:№|N(?:O)?\.?|НОМЕР)\s*[:#-]?\s*(\d{1,4})(?:\b|$)",
        flags=re.IGNORECASE,
    )
    current_parent_position = ""
    for page_number, page_text in enumerate(page_texts, start=1):
        lines = str(page_text or "").splitlines()
        markers: list[tuple[int, str]] = []
        for line_number, line in enumerate(lines, start=1):
            marker = parent_marker.search(line)
            if marker:
                markers.append((line_number, marker.group(1)))
        page_rows: list[dict[str, Any]] = []
        for header_index, header in enumerate(lines):
            upper_header = header.upper()
            if not all(label in upper_header for label in column_labels):
                continue
            starts = [upper_header.index(label) for label in column_labels]
            if starts != sorted(starts) or starts[0] <= 0:
                continue
            current: dict[str, Any] | None = None

            def append_current() -> None:
                nonlocal current
                if current is None:
                    return
                quantity_text = _clean_value(" ".join(current.pop("quantity_parts")))
                quantity_match = re.fullmatch(
                    r"([0-9][\d\s.,]*)\s*([A-Za-zА-Яа-яЁё.]+)",
                    quantity_text,
                )
                quantity = _parse_decimal(quantity_match.group(1)) if quantity_match else None
                unit = _clean_value(quantity_match.group(2)).rstrip(".") if quantity_match else ""
                row = {
                    key: _clean_value(" ".join(value)) if isinstance(value, list) else value
                    for key, value in current.items()
                }
                row.update({"quantity": _decimal_to_float_raw(quantity), "unit": unit})
                if row.get("source_name") and quantity is not None and unit:
                    parent = current_parent_position
                    for marker_line, marker_position in markers:
                        if marker_line <= int(row.get("source_line_number") or 0):
                            parent = marker_position
                    row["parent_position_number"] = parent
                    page_rows.append(row)
                current = None

            for line_offset, line in enumerate(lines[header_index + 1 :], start=header_index + 2):
                padded = line + " " * max(0, starts[-1] + 80 - len(line))
                prefix = padded[: starts[0]].strip()
                row_match = re.fullmatch(r"(\d{1,4})[.)]?", prefix)
                if prefix and row_match is None:
                    append_current()
                    continue
                if row_match is not None:
                    append_current()
                    current = {
                        "annex_row_number": row_match.group(1),
                        "source_name": [],
                        "manufacturer": [],
                        "brand": [],
                        "source_model": [],
                        "quantity_parts": [],
                        "article": [],
                        "source_page_number": page_number,
                        "source_line_number": line_offset,
                    }
                if current is None:
                    continue
                values = [
                    padded[starts[index] : starts[index + 1]].strip()
                    for index in range(len(starts) - 1)
                ]
                values.append(padded[starts[-1] :].strip())
                for key, value in zip(
                    ("source_name", "manufacturer", "brand", "source_model", "quantity_parts", "article"),
                    values,
                ):
                    if value:
                        current[key].append(value)
            append_current()
        if markers:
            current_parent_position = markers[-1][1]
        rows.extend(page_rows)
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for row in rows:
        identity = tuple(
            str(row.get(key) or "")
            for key in (
                "parent_position_number",
                "annex_row_number",
                "source_name",
                "manufacturer",
                "brand",
                "source_model",
                "quantity",
                "unit",
                "article",
            )
        )
        if identity not in seen:
            seen.add(identity)
            deduped.append(row)
    return deduped


def _extract_customs_annex_rows_from_pdf(file_bytes: bytes) -> list[dict[str, Any]]:
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(BytesIO(file_bytes))
        page_texts = [page.extract_text(extraction_mode="layout") or "" for page in reader.pages]
    except Exception:
        return []
    return _extract_customs_annex_rows_from_layout_pages(page_texts)


def _enrich_customs_goods_items_from_pdf_layout(parsed: dict[str, Any], file_bytes: bytes) -> dict[str, Any]:
    return _enrich_customs_goods_items_from_annex_rows(
        parsed,
        _extract_customs_annex_rows_from_pdf(file_bytes),
    )


def _enrich_customs_goods_items_from_annex_rows(
    parsed: dict[str, Any],
    annex_rows: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    normalized = dict(parsed.get("normalized_parse") or {})
    if str(normalized.get("document_type") or "") != FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION:
        return parsed
    goods_items = [dict(item) for item in normalized.get("goods_items") or [] if isinstance(item, Mapping)]
    annex_rows = [dict(row) for row in annex_rows if isinstance(row, Mapping)]
    quantities = [_parse_decimal(row.get("quantity")) for row in annex_rows]
    if not annex_rows:
        return parsed
    goods_by_position = {
        str(item.get("position_number") or "").strip(): item
        for item in goods_items
        if str(item.get("position_number") or "").strip()
    }
    sole_parent_position = next(iter(goods_by_position), "") if len(goods_by_position) == 1 else ""
    annex_items: list[dict[str, Any]] = []
    for annex_row in annex_rows:
        parent_position = _clean_value(annex_row.get("parent_position_number")) or sole_parent_position
        parent_item = goods_by_position.get(parent_position) or {}
        parent_identifiers = dict(parent_item.get("identifiers") or {})
        identifiers = {
            key: _clean_value(annex_row.get(source_key))
            for key, source_key in (
                ("manufacturer", "manufacturer"),
                ("brand", "brand"),
                ("source_model", "source_model"),
                ("article", "article"),
            )
            if _clean_value(annex_row.get(source_key))
        }
        customs_code = _clean_value(parent_identifiers.get("customs_code"))
        if customs_code:
            identifiers["customs_code"] = customs_code
        source_barcode = _clean_value(annex_row.get("barcode"))
        if source_barcode:
            identifiers["barcode"] = source_barcode
        annex_items.append(
            {
                "parent_position_number": parent_position,
                "annex_row_number": _clean_value(annex_row.get("annex_row_number")),
                "source_name": _clean_value(annex_row.get("source_name")),
                "article": _clean_value(annex_row.get("article")),
                "source_model": _clean_value(annex_row.get("source_model")),
                "quantity": _decimal_to_float_raw(_parse_decimal(annex_row.get("quantity"))),
                "unit": _clean_value(annex_row.get("unit")),
                "barcode": source_barcode,
                "identifiers": identifiers,
            }
        )
    annex_quantity_total = sum((quantity for quantity in quantities if quantity is not None), Decimal("0"))
    normalized["annex_items"] = annex_items
    normalized["annex_item_count"] = len(annex_items)
    normalized["annex_quantity_total"] = (
        _decimal_to_float_raw(annex_quantity_total)
        if all(quantity is not None for quantity in quantities)
        else None
    )
    normalized["annex_quantity_conserved"] = bool(
        annex_items
        and all(quantity is not None for quantity in quantities)
        and all(_clean_value(item.get("unit")) for item in annex_items)
    )
    normalized["annex_parent_position_count"] = len(
        {str(item.get("parent_position_number") or "") for item in annex_items if item.get("parent_position_number")}
    )
    normalized["annex_parent_positions_complete"] = bool(
        goods_items
        and annex_items
        and all(str(item.get("parent_position_number") or "") in goods_by_position for item in annex_items)
        and all(position in {str(item.get("parent_position_number") or "") for item in annex_items} for position in goods_by_position)
    )
    normalized["annex_items_parser_version"] = CUSTOMS_ANNEX_ITEMS_PARSER_VERSION
    parsed["normalized_parse"] = normalized
    raw_parse = dict(parsed.get("raw_parse") or {})
    raw_parse["customs_annex_row_count"] = len(annex_rows)
    parsed["raw_parse"] = raw_parse
    return parsed


def _is_text_layer_sufficient(text: str) -> bool:
    normalized = _normalize_text(text)
    if len(normalized) < 80:
        return False
    letters = sum(1 for char in normalized if char.isalpha())
    return letters >= 20


def _rate_result_to_dict(rate: UsdRateResult) -> dict[str, Any]:
    return {
        "requested_date": rate.requested_date,
        "effective_date": rate.effective_date,
        "rate_value": _decimal_to_float(rate.rate_value),
        "source": rate.source,
        "status": rate.status,
        "error": rate.error,
    }


def _parse_date(value: Any) -> str:
    raw = _clean_value(value)
    if not raw:
        return ""
    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", raw)
    if match:
        day, month, year = match.groups()
        year = ("20" + year) if len(year) == 2 else year
        return _safe_iso_date(int(year), int(month), int(day))
    match = re.search(r"(\d{1,2})\s+([А-Яа-яA-Za-z]+)\s+(\d{4})", raw)
    if match:
        day, month_name, year = match.groups()
        month = _RU_MONTHS.get(month_name.casefold())
        if month:
            return _safe_iso_date(int(year), month, int(day))
    match = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", raw)
    if match:
        year, month, day = match.groups()
        return _safe_iso_date(int(year), int(month), int(day))
    return ""


def _optional_iso_date(value: Any) -> str:
    raw = _clean_value(value)
    if not raw:
        return ""
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return _parse_date(raw)


def _normalize_datetime(value: Any) -> str:
    raw = _clean_value(value)
    if not raw:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z?", raw):
        return raw if raw.endswith("Z") else raw + "Z"
    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})\s*(?:в\s*)?(\d{1,2}):(\d{2})(?::(\d{2}))?", raw, flags=re.I)
    if not match:
        return ""
    day, month, year, hour, minute, second = match.groups()
    year = ("20" + year) if len(year) == 2 else year
    try:
        parsed = datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second or "0"),
        )
    except ValueError:
        return ""
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_iso_date(year: int, month: int, day: int) -> str:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def _date_from_declaration_number(value: Any) -> str:
    raw = str(value or "")
    match = re.search(r"/(\d{2})(\d{2})(\d{2})/", raw)
    if not match:
        return ""
    day, month, year = match.groups()
    return _safe_iso_date(2000 + int(year), int(month), int(day))


def _extract_customs_declaration_number(text: str) -> str:
    header_inline = _first_match(
        text,
        r"ДЕКЛАРАЦИЯ\s+НА\s+ТОВАРЫ[^\n\r]*(?:[AА]\s*)?(\d{8}/\d{6}/\d{6,})",
    )
    if header_inline:
        return header_inline
    lines = _text_to_lines(text)
    for index, line in enumerate(lines):
        if "ДЕКЛАРАЦИЯ НА ТОВАРЫ" not in line.upper():
            continue
        for offset in (0, -1, 1, -2, 2, -3, 3, -4, 4):
            candidate_index = index + offset
            if candidate_index < 0 or candidate_index >= len(lines):
                continue
            candidate = _first_match(lines[candidate_index], r"\b(\d{8}/\d{6}/\d{6,})\b")
            if candidate:
                return candidate
    return _first_match(text, r"\b(\d{8}/\d{6}/\d{6,})\b")


def _extract_customs_goods_items(text: str) -> list[dict[str, Any]]:
    """Extract deterministic item evidence without guessing from aggregate DT rows.

    Customs PDF text layers vary considerably.  This bounded parser accepts only
    explicit position headers and labeled fields.  Unlabeled weights, totals and
    neighbouring numbers are deliberately ignored so an absent item table cannot
    become an invented SKU allocation.
    """

    lines = _text_to_lines(text)
    headers: list[tuple[int, str, str]] = []
    header_pattern = re.compile(
        r"^(?:ТОВАР|ТОВАРНАЯ\s+ПОЗИЦИЯ|ПОЗИЦИЯ|ITEM)\s*(?:№|N|NO\.?|NUMBER)?\s*[:#-]?\s*(\d{1,4})\b",
        flags=re.I,
    )
    for index, line in enumerate(lines):
        match = header_pattern.search(_clean_value(line))
        if match:
            headers.append((index, match.group(1), ""))
    if not headers:
        standard_header_pattern = re.compile(
            r"^(\d{1,4})\s+(\d{10})\s+[СC]\s+[NН]\b",
            flags=re.I,
        )
        for index, line in enumerate(lines):
            match = standard_header_pattern.search(_clean_value(line))
            if match:
                headers.append((index, match.group(1), match.group(2)))
    items: list[dict[str, Any]] = []
    for header_index, (start, position_number, header_customs_code) in enumerate(headers):
        end = headers[header_index + 1][0] if header_index + 1 < len(headers) else len(lines)
        block_lines = lines[start:end]
        block = "\n".join(block_lines)
        source_name = _customs_item_labeled_value(
            block_lines,
            (
                r"(?:НАИМЕНОВАНИЕ(?:\s+ТОВАРА|\s+ИЗ\s+ДТ)?|ОПИСАНИЕ(?:\s+ТОВАРА)?|DESCRIPTION|GOODS\s+DESCRIPTION)",
            ),
        )
        quantity, unit = _extract_customs_item_quantity(block)
        quantity_evidence = "explicit_quantity_or_supplementary_unit" if quantity is not None else ""
        if quantity is None and header_customs_code:
            _, net_weight = _extract_standard_customs_item_weights(block_lines[1:7])
            if net_weight is not None:
                quantity = net_weight
                unit = "кг"
                quantity_evidence = "dt_box_38_net_weight_kg"
        barcode = _customs_item_labeled_value(
            block_lines,
            (r"(?:ШТРИХКОД|ШК|BARCODE|EAN|GTIN)",),
        )
        barcode = re.sub(r"\D+", "", barcode)
        if barcode and not 6 <= len(barcode) <= 32:
            barcode = ""
        customs_code = _customs_item_labeled_value(
            block_lines,
            (r"(?:КОД\s+ТН\s*ВЭД|ТН\s*ВЭД|HS\s*CODE|COMMODITY\s*CODE)",),
        )
        customs_code = customs_code or header_customs_code
        source_model = _customs_item_labeled_value(
            block_lines,
            (r"(?:МОДЕЛЬ|АРТИКУЛ|MODEL|ARTICLE|VENDOR\s*CODE)",),
        )
        identifiers = {
            key: value
            for key, value in (
                ("barcode", barcode),
                ("customs_code", customs_code),
                ("source_model", source_model),
            )
            if value
        }
        items.append(
            {
                "position_number": position_number,
                "source_name": source_name,
                "quantity": _decimal_to_float_raw(quantity),
                "unit": unit,
                "barcode": barcode,
                "identifiers": identifiers,
                "evidence_status": "deterministic_dt_item_fields",
                "quantity_evidence": quantity_evidence,
            }
        )
    return items


def _customs_item_labeled_value(
    lines: list[str],
    label_patterns: tuple[str, ...],
) -> str:
    for index, line in enumerate(lines):
        cleaned = _clean_value(line)
        for label_pattern in label_patterns:
            match = re.match(
                rf"^\s*{label_pattern}\s*(?:[:：=-]|\s)\s*(.*?)\s*$",
                cleaned,
                flags=re.I,
            )
            if not match:
                continue
            value = _clean_value(match.group(1))
            if value:
                return value
            if index + 1 < len(lines):
                next_value = _clean_value(lines[index + 1])
                if next_value:
                    return next_value
    return ""


def _extract_customs_item_quantity(block: str) -> tuple[Decimal | None, str]:
    patterns = (
        r"(?:КОЛИЧЕСТВО(?:\s+В\s+ДОП(?:ОЛНИТЕЛЬНОЙ)?\.?\s+ЕДИНИЦЕ)?|QUANTITY)\s*(?:[:：=-]|\s)\s*([\d\s.,]+)\s*([A-Za-zА-Яа-яЁё.]+)",
        r"(?:ДОПОЛНИТЕЛЬНАЯ\s+ЕДИНИЦА|SUPPLEMENTARY\s+UNIT)\s*(?:[:：=-]|\s)\s*([\d\s.,]+)\s*([A-Za-zА-Яа-яЁё.]+)",
        r"^\s*41\s+[^\n\r]*?([\d\s.,]+)\s*([A-Za-zА-Яа-яЁё.]+)\s*$",
    )
    for pattern in patterns:
        match = re.search(pattern, block, flags=re.I | re.M)
        if not match:
            continue
        quantity = _parse_decimal(match.group(1))
        unit = _clean_value(match.group(2)).rstrip(".")
        if quantity is not None and quantity >= 0 and unit:
            return quantity, unit
    return None, ""


def _parse_delivery_days(value: str) -> tuple[int | None, int | None]:
    match = re.search(r"(\d{1,3})\s*[-–]\s*(\d{1,3})\s*(?:дн|day|календар)", value, flags=re.I)
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _parse_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int | float):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    raw = str(value).strip()
    if not raw:
        return None
    raw = raw.replace("\u00a0", " ").replace("\u202f", " ")
    raw = re.sub(r"[^\d,.\-]", "", raw.replace(" ", ""))
    if not raw or raw in {"-", ".", ","}:
        return None
    if "," in raw and "." not in raw:
        raw = raw.replace(",", ".")
    elif "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _decimal_to_float(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))


def _decimal_to_float_raw(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


def _decimal_to_display(value: Decimal | None) -> str:
    if value is None:
        return ""
    normalized = value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    return str(int(normalized)) if normalized == normalized.to_integral() else str(normalized)


def _decimal_to_storage(value: Decimal | None) -> str:
    return _decimal_to_display(value)


def _quantize_rate(value: Decimal) -> Decimal:
    return value.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)


def _safe_div(numerator: Decimal | None, denominator: Decimal | None) -> Decimal | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def _percent(numerator: Decimal | None, denominator: Decimal | None) -> Decimal | None:
    divided = _safe_div(numerator, denominator)
    return divided * Decimal("100") if divided is not None else None


def _sum_decimal(values: Any) -> Decimal | None:
    total = Decimal("0")
    found = False
    for value in values:
        parsed = _parse_decimal(value)
        if parsed is None:
            continue
        total += parsed
        found = True
    return total if found else None


def _sum_required(*values: Any) -> Decimal | None:
    parsed_values: list[Decimal] = []
    for value in values:
        parsed = _parse_decimal(value)
        if parsed is None:
            return None
        parsed_values.append(parsed)
    return sum(parsed_values, Decimal("0"))


def _positive_decimal(value: Any) -> Decimal | None:
    parsed = _parse_decimal(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _first_match(text: str, pattern: str, *, flags: int = re.I) -> str:
    match = re.search(pattern, text, flags=flags)
    return _clean_value(match.group(1)) if match else ""


def _normalize_text(text: str) -> str:
    normalized = str(text or "").replace("\u00a0", " ")
    normalized = normalized.replace("\u202f", " ")
    normalized = re.sub(r"[ \t]+", " ", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def _text_to_lines(text: str) -> list[str]:
    return [_clean_value(line) for line in str(text or "").splitlines() if _clean_value(line)]


def _clean_value(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\u00a0", " ").replace("\u202f", " ")).strip()


def _normalize_cargo_name(value: str) -> str:
    return _clean_value(value).casefold()


def _normalize_route_place(value: str) -> str:
    cleaned = _clean_value(value)
    if "Гуанчжоу" in cleaned and "Guangzhou" in cleaned:
        return "Guangzhou / Гуанчжоу"
    return cleaned


def _int_or_none(value: Any) -> int | None:
    try:
        raw = re.sub(r"\D+", "", str(value or ""))
        return int(raw) if raw else None
    except ValueError:
        return None


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item or "").strip()]


def _dedupe_strings(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        item = str(value or "").strip()
        if not item or item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _safe_filename(value: str) -> str:
    raw = Path(str(value or "financial-document.pdf")).name
    raw = raw.replace("/", "_").replace("\\", "_").strip()
    return raw or "financial-document.pdf"


def _financial_document_content_type(filename: str, uploaded_content_type: str | None) -> str:
    explicit = str(uploaded_content_type or "").split(";", 1)[0].strip().lower()
    if explicit:
        return explicit
    suffix = Path(filename).suffix.lower()
    if suffix == ".xls":
        return "application/vnd.ms-excel"
    if suffix == ".xlsx":
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return FINANCIAL_DOCUMENT_CONTENT_TYPE


def _confirmation_datetime(value: str) -> datetime:
    normalized = str(value or "").strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _confirmation_expiry(created_at: str, ttl_seconds: int) -> str:
    ttl = max(60, min(int(ttl_seconds or 900), 3600))
    return (
        _confirmation_datetime(created_at) + timedelta(seconds=ttl)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _confirmation_is_expired(expires_at: str, now: str) -> bool:
    return _confirmation_datetime(now) >= _confirmation_datetime(expires_at)


def _financial_document_semantic_key_from_parse(
    normalized: Mapping[str, Any],
) -> tuple[str, str, str, str, str]:
    return (
        str(normalized.get("document_type") or "").strip().lower(),
        str(
            normalized.get("document_number")
            or normalized.get("invoice_number")
            or normalized.get("declaration_number")
            or normalized.get("document_title")
            or ""
        ).strip().lower(),
        str(
            normalized.get("document_date")
            or normalized.get("invoice_date")
            or normalized.get("quote_date")
            or normalized.get("declaration_date")
            or ""
        ).strip(),
        str(
            _parse_decimal(
                normalized.get("total_amount_rub")
                if normalized.get("total_amount_rub") is not None
                else normalized.get("total_amount")
            )
            or ""
        ),
        str(normalized.get("currency") or "").strip().upper(),
    )


def _financial_document_semantic_key(
    document: Mapping[str, Any],
) -> tuple[str, str, str, str, str]:
    amount = (
        document.get("total_amount_rub")
        if document.get("total_amount_rub") is not None
        else document.get("total_amount")
    )
    return (
        str(document.get("document_type") or "").strip().lower(),
        str(document.get("document_number") or "").strip().lower(),
        str(document.get("document_date") or "").strip(),
        str(_parse_decimal(amount) or ""),
        str(document.get("currency") or "").strip().upper(),
    )


def _financial_document_preview_projection(
    normalized: Mapping[str, Any],
    *,
    filename: str,
    file_sha256: str,
) -> dict[str, Any]:
    semantic = _financial_document_semantic_key_from_parse(normalized)
    return {
        "document_type": semantic[0],
        "document_number": semantic[1],
        "document_date": semantic[2],
        "vendor": str(
            normalized.get("vendor") or normalized.get("bank") or ""
        ),
        "amount": (
            normalized.get("total_amount_rub")
            if normalized.get("total_amount_rub") is not None
            else normalized.get("total_amount")
        ),
        "currency": str(normalized.get("currency") or ""),
        "filename": filename,
        "file_sha256": file_sha256,
    }


def _financial_document_preview_results(
    parsed: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return stable selectable findings from the existing canonical parser."""

    normalized = dict(parsed.get("normalized_parse") or {})
    warnings = _string_list(parsed.get("warnings"))
    errors = _string_list(parsed.get("errors"))
    classification = dict(parsed.get("classification") or {})
    classification_reasons = _string_list(classification.get("reasons"))
    classification_warnings = _string_list(classification.get("warnings"))
    expense_lines = [
        dict(item) for item in parsed.get("expense_lines") or [] if isinstance(item, Mapping)
    ]
    source_rows = expense_lines or [
        {
            "category": str(normalized.get("document_type") or "document"),
            "description": str(
                normalized.get("document_title")
                or normalized.get("document_number")
                or "Документ"
            ),
            "amount": (
                normalized.get("total_amount_rub")
                if normalized.get("total_amount_rub") is not None
                else normalized.get("total_amount")
            ),
            "currency": str(normalized.get("currency") or ""),
            "status": (
                FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR
                if errors
                else FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
                if warnings
                else FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED
            ),
        }
    ]
    results: list[dict[str, Any]] = []
    for index, row in enumerate(source_rows, start=1):
        status = str(row.get("status") or "").strip().lower()
        raw_confidence = row.get("confidence")
        confidence = str(raw_confidence or "").strip().lower()
        if isinstance(raw_confidence, (int, float, Decimal)):
            numeric_confidence = Decimal(str(raw_confidence))
            confidence = (
                "strong"
                if numeric_confidence >= Decimal("0.8")
                else "probable"
                if numeric_confidence >= Decimal("0.6")
                else "weak"
            )
        if not confidence:
            confidence = (
                "weak"
                if status
                in {
                    EXPENSE_LINE_STATUS_NEEDS_REVIEW,
                    EXPENSE_LINE_STATUS_POSSIBLE_NOT_INCLUDED,
                    FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW,
                    FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR,
                }
                else "strong"
            )
        result_warnings = _dedupe_strings(
            [
                *warnings,
                *classification_warnings,
                *_string_list(row.get("warnings")),
                *_string_list(row.get("reasons")),
            ]
        )
        material = {
            "index": index,
            "document_type": str(normalized.get("document_type") or ""),
            "category": str(row.get("category") or ""),
            "description": str(row.get("description") or row.get("label") or ""),
            "amount": str(row.get("amount") or ""),
            "amount_rub": str(row.get("amount_rub") or ""),
            "currency": str(row.get("currency") or ""),
            "status": status,
        }
        result_id = "result_" + hashlib.sha256(
            json.dumps(material, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()[:24]
        import_allowed = status != FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR
        results.append(
            {
                "result_id": result_id,
                "expense_line_index": index if expense_lines else None,
                "document_type": str(normalized.get("document_type") or ""),
                "category": str(row.get("category") or ""),
                "description": str(row.get("description") or row.get("label") or ""),
                "amount": row.get("amount_rub") if row.get("amount_rub") is not None else row.get("amount"),
                "currency": "RUB" if row.get("amount_rub") is not None else str(row.get("currency") or ""),
                "status": status or FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED,
                "confidence": confidence,
                "reasons": _dedupe_strings(
                    [*classification_reasons, *_string_list(row.get("reasons"))]
                ),
                "warnings": result_warnings,
                "import_allowed": import_allowed,
                "default_selected": bool(import_allowed),
            }
        )
    return results


def _financial_document_duplicate_projection(
    document: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "document_id": str(document.get("document_id") or ""),
        "document_type": str(document.get("document_type") or ""),
        "document_number": str(document.get("document_number") or ""),
        "document_date": str(document.get("document_date") or ""),
        "vendor": str(document.get("vendor") or ""),
        "amount": (
            document.get("total_amount_rub")
            if document.get("total_amount_rub") is not None
            else document.get("total_amount")
        ),
        "currency": str(document.get("currency") or ""),
        "file_sha256": str(document.get("file_sha256") or ""),
        "parse_status": str(document.get("parse_status") or ""),
    }


def _financial_document_revision(document: Mapping[str, Any]) -> str:
    material = {
        "document_id": str(document.get("document_id") or ""),
        "updated_at": str(document.get("updated_at") or ""),
        "parse_status": str(document.get("parse_status") or ""),
        "file_sha256": str(document.get("file_sha256") or ""),
        "expense_lines": [
            {
                "line_id": str(item.get("line_id") or ""),
                "amount_rub": item.get("amount_rub"),
                "status": str(item.get("status") or ""),
            }
            for item in document.get("expense_lines") or []
        ],
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(
            material, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def _document_allocated_amount(document: Mapping[str, Any]) -> float:
    return float(
        sum(
            (
                _parse_decimal(item.get("amount_rub")) or Decimal("0")
                for item in document.get("expense_lines") or []
                if str(item.get("status") or EXPENSE_LINE_STATUS_PARSED)
                in {EXPENSE_LINE_STATUS_PARSED, FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED}
            ),
            Decimal("0"),
        )
    )


def _restored_parse_status(document: Mapping[str, Any]) -> str:
    if _string_list(document.get("errors")):
        return FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR
    if _string_list(document.get("warnings")):
        return FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
    return FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED


def _relative_to_runtime(runtime_dir: Path, target_path: Path) -> str:
    try:
        return str(target_path.resolve().relative_to(runtime_dir.resolve()))
    except ValueError:
        return str(target_path)


def _path_is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _default_timestamp_factory() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


_RU_MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}
