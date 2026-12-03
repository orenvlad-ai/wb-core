"""Commercial amounts on a revised factory invoice, in CNY.

Factory claims are distinct from cash payments and existing supplier advances.
The original workbook and its printed figures remain source evidence.
"""
from decimal import Decimal, InvalidOperation
import re
import unicodedata

CENT = Decimal("0.01")


def amount(value, *, precision=CENT, positive=False):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or abs(result) > Decimal("1000000000000"):
            raise ValueError
        if result < 0 or (positive and not result) or result.quantize(precision) != result:
            raise ValueError
    except (ValueError, InvalidOperation):
        raise ValueError(f"Недопустимое число: {value!s:.80}") from None
    return result


def factory_footer(sheet, *, last_line, no_column, amount_column):
    """Recognise a priced goods subtotal followed by a freight and settlement block."""
    subtotal_row = last_line + 1
    shipping_row = subtotal_row + 1
    if shipping_row > sheet.max_row:
        return None
    freight_label = unicodedata.normalize("NFKC", str(sheet.cell(shipping_row, no_column).value or "")).casefold()
    if "shipping cost" not in freight_label and "运费" not in freight_label:
        return None
    def value(row):
        return amount(sheet.cell(row, amount_column).value)
    gross = value(subtotal_row)
    freight = value(shipping_row)
    credits = []
    for row in range(shipping_row + 1, min(shipping_row + 33, sheet.max_row + 1)):
        label = str(sheet.cell(row, no_column).value or "").strip()
        if "总值" in label or re.search(r"\btotal\b", label, re.I):
            net = value(row)
            if gross + freight - sum(amount(item["amount_cny"]) for item in credits) != net:
                raise ValueError("Итог после зачётов расходится с суммой строк инвойса")
            return {"gross_cny": str(gross), "freight_cny": str(freight),
                    "credits": credits, "net_before_payments_cny": str(net)}
        if not label and sheet.cell(row, amount_column).value is None:
            continue
        if "赔付" in label or "компенсац" in label.lower():
            kind = "compensation"
        elif "多余货款" in label or "переплат" in label.lower():
            kind = "supplier_advance"
        else:
            raise ValueError(f"Не распознана строка взаиморасчётов {row}: {label[:120]}")
        refs = sorted(set(re.findall(r"(?i)\b[0-9]{2}GN[0-9]+\b", label.upper())))
        credits.append({"kind": kind, "source_invoices": refs, "label": label,
                        "amount_cny": str(value(row)), "worksheet_row": row})
    raise ValueError("В инвойсе отсутствует итог после зачётов")


def commercial_totals(*, goods, quantity, freight, credits, paid):
    gross = amount(goods)
    units = amount(quantity, precision=Decimal(1), positive=True)
    compensation = sum((amount(row["amount_cny"]) for row in credits if row["kind"] == "compensation"), Decimal(0))
    advance = sum((amount(row["amount_cny"]) for row in credits if row["kind"] == "supplier_advance"), Decimal(0))
    if any(row["kind"] not in {"compensation", "supplier_advance"} for row in credits):
        raise ValueError("Неизвестный вид зачёта")
    purchase = gross - compensation
    due = purchase + amount(freight) - advance
    if purchase <= 0 or due < 0:
        raise ValueError("Зачёты превышают стоимость инвойса")
    return {"goods_cny": str(gross), "compensation_cny": str(compensation),
            "purchase_cny": str(purchase), "average_purchase_cny": str(purchase / units),
            "freight_cny": str(amount(freight)), "supplier_advance_cny": str(advance),
            "net_before_payments_cny": str(due), "paid_cny": str(amount(paid)),
            "balance_cny": str(due - amount(paid))}
