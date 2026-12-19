"""Route and amount evidence for logistics bills at a China receipt."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re

from packages.application.supplier_financial_documents import extract_pdf_text_layer


_LEGS = ("Перевозка по Китаю", "Переход границы", "Доставка по России")
# A category such as border_expedition also occurs on domestic invoices.
# Use an ordered route, never the supplier's address, the price or the filename.
_PLACES = (
    r"guangzhou|гуанчжоу",
    r"suifenhe|суйф[эе]нь?х[эе]",
    r"пограничный|pogranichny[yi]?",
    r"москва|moscow",
)
_STOP = r"(?<!\w)(?:" + "|".join(_PLACES) + r")(?!\w)"
_POINT = r"(?:г\.?\s*)?" + _STOP + r"(?:\s*\((?:кнр|рф|китай|россия|china|russia)\))?"
_EDGE = r"\s*(?:[-–—]+>?|→)\s*"
_ROUTE = re.compile(_POINT + "(?:" + _EDGE + _POINT + ")+", re.I)
_VALID = {"parsed", "confirmed"}


def _legs(text, *, invoice=False):
    if invoice:
        # In a PDF a long item can wrap between the unit, price and sum columns.
        # The city pair must be inside a service description, not bank details.
        # Drop bank details before the item table, retaining real service lines.
        text = re.split(r"(?i)наименование\s+(?:товара|услуг)|товары\s*\(работы|основание\s*:", text)[-1]
        text = re.split(r"(?i)\bитого\s*:", text)[0]
        matches = list(re.finditer(r"\bмаршрут(?:у)?\s*[:.]?\s*", text, flags=re.I))
        parts = [text[m.end():] for m in matches if re.search(
            r"(?i)экспедирован|перевозк|груз|доставк|транспортн", text[max(0, m.start()-160):m.start()])]
    else:
        parts = [text]
    result = set()
    for part in parts:
        if invoice:
            # With pdftotext -layout the quantity and two prices can interrupt
            # a wrapped route immediately after the town, before its country.
            part = re.sub(r"[ \t]+(?:\d+[ \t]+)?шт\.?[ \t]+(?:\d[\d \t\xa0]*[.,]\d\d[ \t]*){2}\r?\n", " ", part)
        part = re.sub(r"\s+", " ", part).strip()
        if invoice:
            part = re.sub(r"^(?:г\.\s*)?(?:\d[\d\s,.]*\s+)?(?:шт\.?\s+)?[\d\s,.]*", "", part)
        match = _ROUTE.match(part)
        if not match or re.match(_EDGE + r"|\s*\(", part[match.end():]):
            return set()
        # A literal route field must not silently discard an unknown endpoint.
        if not invoice and part[match.end():].strip(" .,"):
            return set()
        points = []
        for stop in re.finditer(_STOP, match[0], flags=re.I):
            point = next(i for i, place in enumerate(_PLACES) if re.fullmatch(place, stop[0], re.I))
            country = re.match(r"\s*\(([^)]+)\)", match[0][stop.end():])
            if country and (country[1].casefold() in {"кнр", "китай", "china"}) != (point < 2):
                return set()
            points.append(point)
        for start, end in zip(points, points[1:]):
            if end <= start:
                return set()
            result.update(range(start, end))
    return result


def _bill_route(doc, runtime_dir):
    route = str(doc.get("route") or "").strip()
    if route and (legs := _legs(route)):
        return legs, ""
    root = Path(runtime_dir).resolve()
    files = root / "supplier_financial_documents" / "files"
    try:
        path = (root / str(doc.get("stored_file_path") or "")).resolve()
        if not path.is_relative_to(files) or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
            raise ValueError("Оригинал счёта недоступен для уточнения маршрута.")
        data = path.read_bytes()
    except (OSError, RuntimeError):
        raise ValueError("Не удалось прочитать оригинал счёта для уточнения маршрута.") from None
    digest = hashlib.sha256(data).hexdigest()
    if not data.startswith(b"%PDF-") or digest != _digest(doc):
        raise ValueError("Оригинал счёта не совпадает с сохранённым документом.")
    text, _, _ = extract_pdf_text_layer(data, filename="invoice.pdf")
    legs = _legs(text, invoice=True)
    if not legs:
        raise ValueError("Не удалось определить участок маршрута. Уточните его по документу.")
    return legs, digest


def _digest(doc):
    return str(doc.get("file_sha256") or "").strip().lower().removeprefix("sha256:")


def _amount(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount > 0 and amount == amount.quantize(Decimal("0.01")):
            return amount
    except ArithmeticError:
        pass
    raise ValueError("Не подтверждена сумма в рублях.")


def _bill_total(doc, lines):
    if doc.get("parse_status") not in _VALID or not doc.get("document_id") or not doc.get("supplier_order_id"):
        raise ValueError("Нет подтверждённого счёта для этой поставки.")
    try:
        date.fromisoformat(doc.get("document_date") or "")
    except (ValueError, TypeError):
        raise ValueError("Не указана дата счёта.") from None
    currency = doc.get("currency")
    if currency != "RUB":
        raise ValueError("Для расчёта требуется подтверждённый рублёвый счёт.")
    total = _amount(doc.get("total_amount_rub"))
    if _amount(doc.get("total_amount")) != total:
        raise ValueError("Не сходятся суммы счёта в рублях.")
    line_ids = set()
    allocated = Decimal(0)
    for line in lines:
        if (not line.get("line_id") or line["line_id"] in line_ids
                or line.get("supplier_order_id") != doc["supplier_order_id"]
                or line.get("status") not in _VALID or line.get("currency") != currency):
            raise ValueError("Повтор или неподтверждённая строка расхода.")
        line_ids.add(line["line_id"])
        amount = _amount(line.get("amount_rub"))
        if _amount(line.get("amount")) != amount:
            raise ValueError("Сумма расхода расходится со счётом.")
        allocated += amount
    if total != allocated:
        raise ValueError("Сумма строк расходов не совпадает с долей счёта в поставке.")
    return total


def _check_shares(conn, doc):
    """Do not count an original twice, including across different shipments."""
    from packages.application.supplier_ff_checklist import LINES, _peers
    from packages.application.supplier_shared_document_allocation import (
        MARKER, allocate_shared_document, is_allocated_document,
    )

    error = "Не подтверждено распределение общего счёта между поставками."
    try:
        normalized = json.loads(doc.get("normalized_parse_json") or "{}")
        if not isinstance(normalized, dict):
            raise ValueError
        if not re.fullmatch(r"[a-f0-9]{64}", _digest(doc)):
            raise ValueError
        peers = _peers(conn, doc)
        if MARKER not in normalized:
            if len(peers) != 1 or peers[0]["document_id"] != doc["document_id"]:
                raise ValueError
            return
        part = normalized[MARKER]
        expected = allocate_shared_document(
            {"normalized_parse": part["source_normalized_parse"], "expense_lines": part["source_expense_lines"]},
            source_sha256=part["source_sha256"], source_filename=part["source_filename"], owners=part["owners"])
        if len(peers) != len(expected):
            raise ValueError
        seen = set()
        for other in peers:
            data = json.loads(other["normalized_parse_json"])
            if not is_allocated_document({**other, "normalized_parse": data}):
                raise ValueError
            owner = data[MARKER]["owner"]
            marker = data[MARKER]
            if (any(marker[k] != part[k] for k in ("source_normalized_parse", "source_expense_lines", "owners"))
                    or data["document_number"] != other["document_number"]
                    or _amount(data["total_amount_rub"]) != _amount(other["total_amount_rub"])):
                raise ValueError
            if owner in seen or _digest(other) != _digest(doc) or (other["document_number"], other["document_date"]) != (
                    doc["document_number"], doc["document_date"]):
                raise ValueError
            seen.add(owner)
            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM {LINES} WHERE financial_document_id=?", (other["document_id"],))]
            if _bill_total(other, rows) != _amount(expected[owner]["normalized_parse"]["total_amount_rub"]):
                raise ValueError
    except (ValueError, AttributeError, TypeError, KeyError, ArithmeticError):
        raise ValueError(error) from None


def logistics_check(documents, expenses, *, runtime_dir, conn):
    lines = defaultdict(list)
    for line in expenses:
        lines[line.get("financial_document_id")].append(line)
    seen, files, numbers, covered = set(), set(), set(), set()
    reasons, messages, cases, sources = [], [], [], []
    total = Decimal(0)
    for doc in sorted(documents, key=lambda d: str(d.get("document_id"))):
        number = str(doc.get("document_number") or "").strip()
        bill = "Счёт № " + number if number else "Счёт без номера"
        identity = (str(doc.get("vendor") or "").casefold().strip(), number.casefold(), doc.get("document_date"))
        key, digest = doc.get("document_id"), _digest(doc)
        if not re.search(r"[0-9]", number) or doc.get("document_type") != "logistics_invoice":
            reasons.append("Нужен счёт логиста с номером и датой.")
            continue
        if key in seen or identity in numbers or (digest and digest in files):
            reasons.append(bill + " загружен повторно. Проверьте документы.")
            continue
        files.add(digest)
        seen.add(key)
        numbers.add(identity)
        try:
            amount = _bill_total(doc, lines[key])
            _check_shares(conn, doc)
            legs, reread = _bill_route(doc, runtime_dir)
        except ValueError as exc:
            reasons.append(f"{bill}. {exc}")
            continue
        title = ", ".join(_LEGS[i] for i in sorted(legs))
        if reread:
            sources.append((key, reread, sorted(legs)))
        total += amount
        messages.append(f"{bill} · {title} · {amount:.2f} ₽")
        covered.update(legs)
        if len(legs) > 1:
            cases.append({
                "id": f"logistics:{key}", "key": "logistics", "title": bill, "required": True,
                "expected": "Отдельный счёт на каждый участок.",
                "found": f"Объединены участки — {title}.",
                "actions": [{"value": "combined", "label": "Подтвердить объединённый счёт"}],
                "entries": [{"id": key, "label": bill, "amount_rub": str(amount)}],
            })
    if set(lines) - seen:
        reasons.append("Есть строки расходов без соответствующего счёта логиста.")
    for i, leg in enumerate(_LEGS):
        if i not in covered:
            reasons.append(f"{leg}. Нет подтверждения участка по счёту.")
    return {
        "status": "blocked" if reasons else "review" if cases else "ok",
        "messages": reasons + messages,
        "exceptions": [] if reasons else cases,
        "total_rub": None if reasons else str(total),
        "fingerprint": hashlib.sha256(json.dumps(sources).encode()).hexdigest() if sources else "",
    }
