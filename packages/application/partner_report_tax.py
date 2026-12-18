"""Calculate the management tax against Finance's covered, signed revenue."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


class TaxCoverageError(ValueError):
    """The indexed Finance week cannot support a dated tax calculation."""


def _amount(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (ValueError, InvalidOperation) as exc:
        raise TaxCoverageError("Нет суммы выручки в разбивке Finance") from exc
    if not amount.is_finite():
        raise TaxCoverageError("Некорректная сумма выручки Finance")
    return amount


def week_tax(
    parameters: Mapping[str, Any], metrics: Mapping[str, Any],
    coverage: Mapping[str, Any], week_end: date,
) -> tuple[Decimal, list[dict[str, str]]]:
    changes = parameters.get("tax_rate_changes", [])
    first = parameters.get("tax_effective_from", "")
    rates = [{"effective_from": first, "rate_pct": parameters["tax_rate_pct"]}, *changes]
    base = _amount(metrics.get("profit_revenue_covered", metrics.get("net_revenue")))
    daily = coverage.get("daily_rows")
    bases: dict[int, Decimal] = {}

    def index_for(day: str) -> int:
        if day < first:
            raise TaxCoverageError("На дату операции нет подтверждённой ставки налога")
        return next(i for i in reversed(range(len(rates))) if rates[i]["effective_from"] <= day)

    if not changes and not first:
        bases[0] = base
    else:
        if not isinstance(daily, list):
            raise TaxCoverageError("В Finance нет дневной разбивки для расчёта налога")
        totals = {"covered_sales_revenue_rub": Decimal(0), "covered_returns_revenue_rub": Decimal(0)}
        seen = set()
        for row in daily:
            if not isinstance(row, Mapping):
                raise TaxCoverageError("Некорректная дневная строка Finance")
            sales, returns = (_amount(row.get(key)) for key in totals)
            net = _amount(row.get("covered_net_revenue_rub"))
            if sales - returns != net:
                raise TaxCoverageError("Дневная выручка не сходится с продажами и возвратами")
            totals["covered_sales_revenue_rub"] += sales
            totals["covered_returns_revenue_rub"] += returns
            day = row.get("operation_date")
            if not day and sales == returns == 0:
                continue
            try:
                normalized = date.fromisoformat(day).isoformat()
            except (TypeError, ValueError) as exc:
                raise TaxCoverageError("Не подтверждена дата операции Finance") from exc
            if normalized in seen:
                raise TaxCoverageError("Дублируется дата в разбивке Finance")
            seen.add(normalized)
            index = index_for(normalized)
            bases[index] = bases.get(index, Decimal(0)) + net
        if (sum(bases.values(), Decimal(0)) != base or
                any(value != _amount(coverage.get(key)) for key, value in totals.items())):
            raise TaxCoverageError("Дневные суммы не сходятся с недельной базой Finance")
        if not bases:
            bases[index_for(week_end.isoformat())] = Decimal(0)

    tax = Decimal(0)
    parts = []
    for index, amount in sorted(bases.items()):
        rate = rates[index]
        pct = Decimal(rate["rate_pct"])
        label = format(pct.normalize(), "f") + "%"
        if rate["effective_from"]:
            label += " с " + date.fromisoformat(rate["effective_from"]).strftime("%d.%m.%Y")
        if index + 1 < len(rates):
            last = date.fromisoformat(rates[index + 1]["effective_from"]) - timedelta(days=1)
            label += " по " + last.strftime("%d.%m.%Y")
        subtotal = amount * pct / 100
        tax += subtotal
        parts.append({"label": label, "rate_pct": rate["rate_pct"], "base_rub": str(amount),
                      "tax_rub": str(subtotal), "effective_from": rate["effective_from"]})
    return tax, parts
