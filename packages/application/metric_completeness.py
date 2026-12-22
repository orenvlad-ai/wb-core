"""Presentation of dated metric coverage; it never fills a missing value."""
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, timedelta
import re

from packages.application.ads_spend_presentation import REASONS as SPEND_ISSUES
from packages.application.metric_day_evidence import (
    ADS, BUYER, CAPITAL, DISCOUNT, ORDERS, SEARCH, SELLER, STOCK, WB, Evidence, discount_conflicts, instant, number,
)
from packages.application.metric_directory_catalog import (
    INVENTORY_FBS_FACILITY_PREFIX, INVENTORY_FBS_TOTAL_KEY, RATIOS,
)
from packages.application.sheet_vitrina_v1_buyout_percent import (
    BUYOUT_PERCENT_MATURITY_DAYS, MIN_ORDER_AGREEMENT, aggregate_buyout_percent,
)

ADS_FIELDS = {'ads_views', 'ads_clicks', 'ads_atbs', 'ads_orders', 'ads_sum',
              'ads_sum_price', 'ads_cpc', 'ads_ctr', 'ads_cr'}
ADS_ECONOMICS = {'proxy_profit_3_rub', 'proxy_margin_3_pct', 'proxy_profit_4_rub',
                 'proxy_margin_4_pct', 'proxy_margin_per_unit_rub',
                 'total_proxy_profit_3_rub', 'proxy_margin_3_pct_total',
                 'total_proxy_profit_4_rub', 'proxy_margin_4_pct_total',
                 'proxy_margin_per_unit_rub_total'}


def ads_dependencies(metrics, formulas):
    affected = set(ADS_FIELDS | ADS_ECONOMICS)
    while True:
        before = set(affected)
        for key, metric in metrics.items():
            if metric.calc_type == 'formula':
                formula = formulas.get(metric.calc_ref)
                refs = set(re.findall(r'\{([^}]+)\}', formula.expression)) if formula else set()
            else:
                refs = set(metric.calc_ref.split('/'))
            if refs & affected:
                affected.add(key)
        if before == affected:
            return affected


def ads_partial_presentation(*, rows, slots, statuses, metrics, formulas):
    affected = ads_dependencies(metrics, formulas)
    result = {}
    for status in statuses:
        d = status.diagnostics or {}
        if (status.source_key != 'ads_compact' or status.kind != 'incomplete'
                or d.get('partial_observation_contract') != 'ads_partial_observed_v1'):
            continue
        day = status.column_date
        observed = d.get('source_observed_at', '')
        unresolved = d.get('unresolved_campaign_ids', [])
        reason = ('Реклама за ' + day + ': наблюдаемый вклад кампаний; полный вклад неизвестен. '
                  'Неизвестные кампании: ' + ', '.join(map(str, unresolved)) + '. '
                  'Датированный состав кампаний и затронутых SKU не доказан; точное число SKU неизвестно. '
                  'Наблюдение: ' + observed + '.')
        for row in rows:
            if row[1].split('|', 1)[1] not in affected:
                continue
            result.setdefault(row[1], {})[day] = {
                'source': 'ads_partial_observed_v1', 'source_as_of_date': day,
                'source_observed_at': observed, 'quality_state': 'partial',
                'completeness_state': 'unknown_scope', 'missing_sku_count': None,
                'quality_reason': reason, 'reason': reason,
                'evidence': {'unknown_campaign_ids': unresolved,
                             'dated_roster_state': d.get('dated_roster_state'),
                             'observed_campaign_ids': d.get('observed_campaign_ids', []),
                             'zero_fill_applied': False}}
    return result


def aggregate_counters(rows, *, dates, metrics=None, compact_operands=None):
    """Count only an explicit dated metric scope, intersected with the row scope."""
    metrics = metrics or {}
    sku_rows = {(row.scope_key, row.metric_key): row for row in rows if row.scope_kind == 'SKU'}
    result = []
    for row in rows:
        if row.scope_kind not in ('TOTAL', 'GROUP'):
            result.append(row)
            continue
        cells = dict(row.presentation_by_date)
        for day in dates:
            cell = dict(cells.get(day, {}))
            if cell.get('completeness_state') == 'unknown_scope':
                continue
            evidence = cell.get('evidence') or {}
            if not isinstance(evidence.get('applicable_scope'), list):
                evidence = cell.get('metric_scope_evidence') or evidence
            applicable = evidence.get('applicable_scope')
            dated = evidence.get('operand_date') == day
            if dated and isinstance(applicable, list):
                scope = {str(s) for s in applicable if str(s).startswith('SKU:')}
                # Group identity must be part of this same dated evidence.
                if row.scope_kind == 'GROUP':
                    groups = evidence.get('group_scopes', {})
                    if row.scope_key not in groups:
                        cell.update(completeness_state='unknown_scope', missing_sku_count=None)
                        cells[day] = cell
                        continue
                    scope &= set(groups[row.scope_key])
                scope -= set(evidence.get('inactive_scope', [])) | set(evidence.get('inapplicable_scope', []))
                missing = (set(evidence.get('missing_scope', [])) | set(evidence.get('partial_scope', []))) & scope
                keys = evidence.get('sku_metric_keys', [])
                unknown = False
                for member in scope:
                    for key in keys:
                        source = sku_rows.get((member, key))
                        compact = (compact_operands or {}).get(member + '|' + key) if source is None else None
                        detail = (source.presentation_by_date.get(day, {}) if source else
                                  (compact or {}).get('presentation_by_date', {}).get(day, {}))
                        if detail.get('completeness_state') == 'unknown_scope':
                            unknown = True
                        value = (source.values_by_date.get(day) if source else
                                 (compact or {}).get('values_by_date', {}).get(day))
                        if (source is None and compact is None) or value in (None, '') or detail.get('quality_state') in ('partial', 'inventory_history_partial'):
                            missing.add(member)
                cell.update(completeness_state='unknown_scope' if unknown else 'partial' if missing else 'complete',
                            missing_sku_count=None if unknown else len(missing))
                if missing:
                    cell['quality_reason'] = (str(cell.get('quality_reason') or cell.get('reason') or '') +
                        ' SKU с отсутствующей или неполной метрикой: ' + ', '.join(sorted(missing)) + '.').strip()
            elif (row.metric_key == 'avg_promo_entry_price_best'
                  and (cell.get('aggregation_evidence') or {}).get('zero_denominator')
                  and cell.get('completeness_state') == 'complete'):
                pass  # The report was complete. No member had an offer.
            elif cell.get('quality_state') in ('partial', 'inventory_history_partial') or row.values_by_date.get(day) in (None, ''):
                cell.update(completeness_state='unknown_scope', missing_sku_count=None)
                cell.setdefault('quality_reason', 'Точный датированный состав отсутствующих SKU не подтверждён.')
            if cell:
                cells[day] = cell
        result.append(replace(row, presentation_by_date=cells))
    return result


def evaluator_scope_presentation(*, rows, slots, evaluator, current_date):
    """Freeze the current reporting metric scope; never backdate today's catalog."""
    def dependencies(key, visited=frozenset()):
        if key in visited:
            return []
        metric = evaluator.metrics_by_key.get(key)
        if metric is None:
            return []
        if metric.scope == 'SKU':
            return [key]
        if metric.calc_type == 'formula':
            formula = evaluator.formulas_by_id.get(metric.calc_ref)
            refs = re.findall(r'\{([^}]+)\}', formula.expression) if formula else []
        else:
            refs = metric.calc_ref.split('/')
        return sorted({dep for ref in refs for dep in dependencies(ref, visited | {key})})
    result = {}
    for slot in slots:
        if slot.column_date != current_date and getattr(evaluator, 'working_config_by_slot', None) is None:
            continue
        for row in rows:
            scope, key = row[1].split('|', 1)
            if slot.column_date != current_date:
                from packages.application.cycle_catalog_scopes import WORKING_FUNNEL_METRICS
                if key not in WORKING_FUNNEL_METRICS:
                    continue
            if not (scope == 'TOTAL' or scope.startswith('GROUP:')):
                continue
            keys = dependencies(key)
            if not keys:
                continue
            selected = (evaluator.config_for_metric(key, slot.slot_key)
                        if hasattr(evaluator, 'config_for_metric') else evaluator.enabled_config)
            if selected is None:
                result.setdefault(row[1], {})[slot.column_date] = {
                    'completeness_state': 'unknown_scope', 'missing_sku_count': None,
                    'quality_reason': 'Состав рабочего ассортимента на дату требует сверки.'}
                continue
            members = selected if scope == 'TOTAL' else [item for item in selected if item.group == scope[6:]]
            applicable = ['SKU:' + str(item.nm_id) for item in members]
            missing = ['SKU:' + str(item.nm_id) for item in members
                       if any(evaluator.resolve_sku(k, item.nm_id, slot.slot_key) is None for k in keys)]
            result.setdefault(row[1], {})[slot.column_date] = {
                'metric_scope_evidence': {'operand_date': slot.column_date, 'applicable_scope': applicable,
                    'sku_metric_keys': keys, 'missing_scope': missing,
                    'group_scopes': {scope: applicable} if scope.startswith('GROUP:') else {}},
                'completeness_state': 'partial' if missing else 'complete',
                'missing_sku_count': len(set(missing))}
    return result



# An issue is identified by its original input, not the chain of dependent rows.
_MESSAGES = {
    **SPEND_ISSUES,
    "catalog_unknown": "Не подтверждены состав товаров или группы на дату.",
    "unexpected_sku": "В отчёте есть товар вне проверенного состава.",
    "orders_unknown": "Не подтверждён независимый список заказов на исходную дату.",
    "directory_incomplete": "Нет обязательной метрики или уровня справочника.",
    "rule_unknown": "Правило метрики не подтверждено.",
    "assortment_unknown": "Требуется сверка ассортимента на дату.",
    "activity_unknown": "Не подтверждены заказы и остатки за весь день.",
    "source_missing": "Нет подтверждённого отчёта.",
    "source_mismatch": "Отчёт относится к другому источнику.",
    "date_unconfirmed": "Дата отчёта не подтверждена.",
    "stock_snapshot_missing": "Нет принятого вечернего снимка остатков за день.",
    "wrong_date": "Дата отчёта не совпадает.",
    "stale": "Свежесть отчёта не подтверждена.",
    "coverage_unknown": "Полный охват источника не подтверждён.",
    "version_conflict": "Версия подтверждения не совпадает с составом или связанным источником.",
    "not_covered": "Товар не охвачен проверкой.",
    "fact_missing": "Нет подтверждённого значения в источнике.",
    "not_published": "В публикации нет обязательного значения.",
    "different_value": "Опубликованное значение отличается от подтверждённого.",
    "discount_observation_conflict": "Источник не подтверждает этот замер СПП за день.",
    "order_pair": "Не совпадают количество и сумма заказов за день.",
    "ctr_mismatch": "Открытия API и отчёта продавца несопоставимы.",
    "zero_base": "Есть действия при нулевом основании.",
    "position_zero": "Позиция равна нулю при показах или заказах.",
    "stock_window": "Нет полного снимка склада за 20:00–23:00.",
    "stock_unconfirmed": "Не подтверждены остатки по складу и размерам.",
    "no_facilities": "Не подтверждён состав складов FBS.",
    "campaign_unknown": "Не подтверждены состав, активность или расходы кампаний.",
    "bid_stale": "Нет актуальной ставки до 23:00.",
    "price_stale": "Нет подходящего замера цены за день.",
    "price_pair": "Не подтверждена пара цен за день.",
    "finance_unreconciled": "Сверка операций и сумм отчёта WB не подтверждена.",
    "valuation": "Нет основания оценки всего количества.",
    "buyout_weight": "Заказы исходной даты и вес выкупа не совпадают.",
    "buyout_missing": "Нет подтверждённого отчёта по выкупу за исходную дату.",
    "incomplete_calculation": "Не подтверждена полнота расчёта за день.",
}


@dataclass(frozen=True, order=True)
class Issue:
    source: str
    code: str
    nm_id: int = 0  # no proven SKU scope

    def public(self):
        return dict(source=self.source, code=self.code, nm_id=self.nm_id or None,
                    reason=_MESSAGES[self.code])


@dataclass(frozen=True)
class Check:
    required: bool = True
    issues: frozenset = frozenset()
    note: str = ""


def _failed(source, code, nm=0):
    return Check(issues=frozenset({Issue(source, code, nm)}))


def _confirmed(value, fact):
    expected = fact.get("value")
    return (number(value) and number(expected) and abs(value - expected) <= 0.000001
            and (fact.get("origin") in ("observed", "calculated")
                 or (expected == 0 and fact.get("origin") == "verified_zero")))


def _same_day(stamp, day):
    from packages.business_time import business_date_iso
    return stamp and business_date_iso(stamp) == day


class _Day:
    """Check final cells on the full dated scope. Never compute or replace metric values."""

    def __init__(self, context, values, today, buyout, spend_issues, presentations):
        self.proof = Evidence(context)
        self.values = values
        self.policies = context["rules"]["policies"]
        self.sku = {r["levels"]["SKU"]["key"]: r for r in self.policies.values() if "SKU" in r["levels"]}
        self.cache = {}
        self.day = self.proof.day
        self.due = (date.fromisoformat(self.day) + timedelta(days=BUYOUT_PERCENT_MATURITY_DAYS)).isoformat()
        self.waiting = today < self.due
        self.buyout = buyout
        self.estimated_buyout = bool(buyout and not self.waiting and all(
            number(f.get("agreement")) and float(MIN_ORDER_AGREEMENT) <= f["agreement"] <= 1
            for f in buyout.values()))
        self.spend_issues = spend_issues
        self.discount_conflicts = set(context.get("discount_conflicts", ()))
        if presentations is not None:
            self.discount_conflicts.update(discount_conflicts(context, presentations))

    def value(self, nm, key):
        return self.values.get(f"SKU:{nm}|{key}")

    def check(self, nm, key):
        if (nm, key) not in self.cache:
            self.cache[nm, key] = self._check(nm, key)
        return self.cache[nm, key]

    def _check(self, nm, key):
        rule = self.sku.get(key)
        if not rule:
            return _failed(key, "directory_incomplete")
        spec = rule["levels"]["SKU"]
        scope = "active" if rule["condition"] == "stock" else spec["scope"]
        proof = self.proof
        member = proof.members.get(str(nm))
        if rule["condition"] == "unknown":
            return _failed(key, "rule_unknown")
        if key == "buyoutPercent" and self.waiting:
            return Check(False, note="Ждём до " + self.due)
        if not proof.known:
            return _failed("catalog", "catalog_unknown")
        if key == "buyoutPercent" and self.estimated_buyout:
            # Check the projected pair against the admitted late report. The
            # strict D+1 order cell and all its other consumers are unchanged.
            fact = self.buyout.get(str(nm))
            value = self.value(nm, key)
            if fact is None and value in (None, ""):
                return Check(False, note="Нет пары для расчёта выкупа.")
            if (not fact or not _confirmed(value, fact) or not 0 <= value <= 1
                    or not number(fact.get("order_count")) or fact["order_count"] <= 0):
                return _failed(key, "buyout_weight", nm)
            return Check(note="Расчёт по позднему отчёту WB.")
        if key == "ads_sum" and self.spend_issues.get(nm) in SPEND_ISSUES:
            return _failed(ADS, self.spend_issues[nm], nm)
        if spec["scope"] == "campaigns" and nm in proof.ad_exclusions:
            if self.value(nm, key) not in (None, ""):
                return _failed(ADS, "campaign_unknown", nm)
            return Check(False, note="Нет активности и списаний по кампании вне ассортимента.")
        if scope == "active":
            if member == "out":
                return Check(False, note="Вне ассортимента на дату.")
            if member not in ("in", "new"):
                return _failed("catalog", "assortment_unknown", nm)
            # An inactive SKU can still be an operand of a previously published
            # discount. Its activity and all other metric obligations stay unchanged.
            if proof.activity[nm] == "inactive" and not (key == DISCOUNT and nm in (proof.buyer_applicable or ())):
                return Check(False, note="Подтверждено отсутствие заказов и положительных остатков.")
        inputs = spec["inputs"]
        if inputs == ["facilities"]:
            if not proof.facilities:
                return _failed(STOCK, "no_facilities")
            inputs = proof.facilities
        errors = {issue for dep in inputs for issue in self.check(nm, dep).issues}
        if key == "buyoutPercent":
            errors.update(self.check(nm, "orderCount").issues)
        if errors:
            return Check(issues=frozenset(errors))
        value = self.value(nm, key)
        if key == "buyoutPercent":
            return self._buyout(nm, value)
        if (key in ("orderCount", "orderSum") and spec["gap"] == "no_orders_in_full_report"
                and spec["sources"] == [ORDERS] and nm in proof.order_omissions):
            if all(self.value(nm, field) in (None, "") for field in ("orderCount", "orderSum")):
                return Check(False, note="В полном отчёте нет заказа.")
            return _failed(ORDERS, "order_pair", nm)
        for source in spec["sources"]:
            error = proof.issue(source, nm)
            if error:
                if (error == "coverage_unknown" and (nm, key) in proof.partial_stock
                        and spec["sources"] == [STOCK if key == WB else proof.fbs_source]):
                    if number(value) and value == proof.partial_stock[nm, key]:
                        return Check()
                    return _failed(key, "different_value", nm)
                return _failed(source, error, nm if error in ("not_covered", "price_stale") else 0)
        if scope == "active" and proof.activity[nm] == "unknown" and not number(value):
            # The full funnel can prove 0/0 without proving inactivity. Keep
            # unknown stock and every other metric's own obligations intact.
            if (spec["gap"] == "both_zero" and value in (None, "")
                    and spec["sources"] == [ORDERS] and tuple(inputs) == RATIOS.get(key)
                    and (key != "cartToOrderConversion" or not self.check(nm, "orderSum").issues)
                    and all(self.value(nm, dep) == 0
                            and (fact := proof.fact(ORDERS, nm, dep)).get("value") == 0
                            and fact.get("origin") in ("observed", "verified_zero")
                            for dep in inputs)):
                return self._ratio(key, nm, value)
            return _failed("activity", "activity_unknown", nm)
        if (spec["scope"] == "economic" and proof.dated_economics
                and self.value(nm, "orderCount") and not _confirmed(
                    self.value(nm, "our_wb_unit_cost_rub"), proof.fact(CAPITAL, nm, "our_wb_unit_cost_rub"))):
            return _failed(key, "valuation", nm)
        gap = self._gap(key, nm, spec, value)
        if gap:
            return gap
        if not number(value):
            return _failed(key, "not_published", nm)
        source = proof.value_source(spec)
        if spec["inputs"] and key != "ctr_current":
            fact = proof.calculation(spec, f"SKU:{nm}|{key}", [nm])
            if not fact:
                return _failed(key, "incomplete_calculation", nm)
        else:
            fact = proof.fact(source, nm, key)
        if not _confirmed(value, fact):
            code = "different_value" if _confirmed(fact.get("value"), fact) else "fact_missing"
            return _failed(key, code, nm)
        if rule["group"] in ("capital", "economy"):
            if (fact.get("fully_valued") is False or fact.get("reconciled") is False
                    or (fact.get("preliminary") and not (
                        fact.get("basis") and fact.get("fully_valued") is True and fact.get("reconciled") is True))):
                return _failed(key, "valuation", nm)
            if fact.get("preliminary"):
                return Check(note="Предварительно. Подтверждена оценка всего количества.")
        return Check()

    def _buyout(self, nm, value):
        if not self.proof.orders_known:
            return _failed(ORDERS, "orders_unknown")
        count = self.proof.orders.get(str(nm), 0)
        original = self.value(nm, "orderCount")
        if count != (original if number(original) else 0):
            return _failed("buyoutPercent", "buyout_weight", nm)
        fact = (self.buyout or {}).get(str(nm), {})
        weight = fact.get("order_count")
        if not count:
            if fact and (not number(weight) or weight != 0):
                return _failed("buyoutPercent", "buyout_weight", nm)
            return Check(False, note="За дату нет заказов.")
        if not self.buyout:
            return _failed("buyoutPercent", "buyout_missing")
        if not fact or not number(value):
            return _failed("buyoutPercent", "fact_missing", nm)
        if not number(weight) or weight != count or not 0 <= value <= 1 or not _confirmed(value, fact):
            return _failed("buyoutPercent", "buyout_weight", nm)
        return Check()

    def _gap(self, key, nm, spec, value):
        proof = self.proof
        source = proof.value_source(spec)
        fact = proof.fact(source, nm, key)
        if key in ("orderCount", "orderSum"):
            count = proof.fact(ORDERS, nm, "orderCount")
            amount = proof.fact(ORDERS, nm, "orderSum")
            expected = proof.expected_orders(nm)
            qty, rub = count.get("value"), amount.get("value")
            if (not number(qty) or qty < 0 or int(qty) != qty or not number(rub) or rub < 0
                    or (qty == 0 and (rub != 0 or nm in proof.ordered))
                    or (expected is not None and expected != qty)):
                return _failed(ORDERS, "order_pair", nm)
        if key == "position_avg" and value == 0:
            if any(number(v) and v > 0 for v in (
                self.value(nm, "views_current"), self.value(nm, "orders_current"),
                self.value(nm, "orderCount"),
            )):
                return _failed(key, "position_zero", nm)
            if _confirmed(value, fact):
                return Check(False, note="Нет положительной позиции для среднего.")
        if key == "ctr_current" and self.value(nm, "views_current") == 0 and not number(value):
            views = proof.fact(SEARCH, nm, "views_current")
            if views.get("origin") == "observed" and fact.get("origin") == "zero_denominator":
                return Check(False, note="Нет показов в поиске.")
        if key in RATIOS:
            return self._ratio(key, nm, value)
        if key == WB or key.startswith(INVENTORY_FBS_FACILITY_PREFIX):
            state = proof.quantity(nm, key)
            if state == "verified_absence" and value in (None, ""):
                return Check(False, note="Подтверждено отсутствие строки FBS. Количество не задано.")
            if state:
                return _failed(key, "stock_unconfirmed" if state == "verified_absence" else state, nm)
        if key in ("stock_total", INVENTORY_FBS_TOTAL_KEY) and any(
                not self.check(nm, k).required for k in proof.facilities):
            if value not in (None, ""):
                return _failed(key, "stock_unconfirmed", nm)
            return Check(False, note="Подтверждено отсутствие строки FBS. Точная сумма не определена.")
        if spec["scope"] == "campaigns" and not number(value):
            activity = proof.fact(ADS, nm, "campaign")
            if ("response_complete" not in proof.sources.get(ADS, {})
                    and activity.get("all_outside") is True and proof.members.get(str(nm)) == "out"
                    and activity.get("active") is False and activity.get("spend") == 0
                    and activity.get("reconciled") is True):
                return Check(False, note="Нет активности и списаний по кампании вне ассортимента.")
            return _failed(ADS, "campaign_unknown", nm)
        if key == "ads_bid_search":
            if fact.get("campaign") is False and fact.get("unchanged_since") is not False and not number(value):
                return Check(False, note="Нет активной поисковой кампании.")
            stamp = instant(fact.get("observed_at"))
            if (fact.get("campaign") is not True or not _same_day(stamp, self.day)
                    or fact.get("latest_complete") is not True
                    or fact.get("unchanged_since") is not True):
                return _failed(key, "bid_stale", nm)
        if source in ("prices_snapshot", BUYER):
            stamp = instant(fact.get("observed_at"))
            if (not _same_day(stamp, self.day) or fact.get("latest_valid") is not True
                    or (key != "effective_nonwallet_discount" and number(value) and value <= 0)):
                return _failed(key, "price_stale", nm)
            if source == BUYER:
                seller = instant(fact.get("seller_at"))
                if (fact.get("authenticated") is not True
                        or (key == "buyer_wallet_price_rub" and fact.get("same_pair") is not True)
                        or (key == "effective_nonwallet_discount" and (
                            fact.get("same_pair") is False or not _same_day(seller, self.day)
                            or abs((seller - stamp).total_seconds()) > 300))):
                    return _failed(key, "price_pair", nm)
                if key == DISCOUNT and number(value):
                    receipt = proof.sources[BUYER]
                    if (receipt.get("sealed_observation")
                            and (receipt.get("projection_binding") or fact.get("observation_reference"))
                            and number(fact.get("source_value")) and value != fact["source_value"]):
                        return _failed(BUYER, "different_value", nm)
                    if nm in self.discount_conflicts and _confirmed(value, fact):
                        return _failed(BUYER, "discount_observation_conflict", nm)
        if spec["gap"] == "zero_quantity":
            qty = self.value(nm, spec["inputs"][0]) if spec["inputs"] else fact.get("quantity")
            if not number(qty) or qty < 0:
                return _failed(key, "valuation", nm)
            if qty == 0 and not number(value):
                return Check(False, note="При нулевом количестве цена единицы не требуется.")
        if spec["gap"] == "no_offer" and fact.get("offer") is False and not number(value):
            return Check(False, note="По полной выгрузке нет предложения.")
        if spec["scope"] == "economic" and not number(value):
            if proof.dated_economics:
                accepted = proof.proxy_v4.get(f"SKU:{nm}", {}).get("values", {})
                if key not in accepted or accepted[key] is not None or value not in (None, ""):
                    return _failed(key, "incomplete_calculation", nm)
                if self.value(nm, "orderCount") or self.value(nm, "ads_sum"):
                    return Check(False, note="Для расчёта маржи подтверждён нулевой знаменатель.")
            if not self.value(nm, "orderCount") and not self.value(nm, "ads_sum"):
                return Check(False, note="Подтверждено отсутствие заказов и рекламных расходов.")
        return None

    def _ratio(self, key, nm, value):
        top, bottom = (self.value(nm, k) for k in RATIOS[key])
        if key == "ctr":
            # The zero impression count must be observed, never a filled blank.
            seller = self.proof.fact(SELLER, nm, "open_card_count")
            views = self.proof.fact(SELLER, nm, "view_count")
            if (not _confirmed(top, seller) or seller.get("comparable") is not True
                    or views.get("origin") != "observed"):
                return _failed(key, "ctr_mismatch", nm)
        if not number(bottom) or not number(top):
            if key.startswith("ads_") and not self.check(nm, RATIOS[key][0]).required:
                return Check(False, note="Кампания без активности.")
            if key == "ads_drr" and not self.check(nm, "orderSum").required:
                return Check(False, note="Нет заказов за дату.")
            return _failed(key, "fact_missing", nm)
        if bottom == 0:
            if number(value):
                return _failed(key, "zero_base", nm)
            if key == "ctr" and top > 0:
                return Check(False, note=f"Зафиксировано открытий {top:g} при 0 показов. CTR не определён.")
            if key.startswith("ads_") or top == 0:
                return Check(False, note="Делитель равен нулю.")
            return _failed(key, "zero_base", nm)
        return None


    def aggregate_member(self, nm, key, spec):
        if key == "weighted_search_position" or spec["key"] == "weighted_price_seller_discounted":
            deps = ["orderCount"]
            if key != "weighted_search_position":
                deps.append("orderSum")
            errors = {i for dep in deps for i in self.check(nm, dep).issues}
            if errors:
                return Check(issues=frozenset(errors))
            if not self.value(nm, "orderCount"):
                return Check(False, note="Нет веса по заказам.")
            if key == "weighted_search_position":
                position = self.value(nm, "position_avg")
                issue = self.proof.issue(SEARCH, nm)
                if issue:
                    return _failed(SEARCH, issue, nm if issue == "not_covered" else 0)
                if not _confirmed(position, self.proof.fact(SEARCH, nm, "position_avg")) or position <= 0:
                    return _failed("position_avg", "position_zero" if position == 0 else "fact_missing", nm)
            return Check()
        return self.check(nm, key)

    def aggregate(self, scope, members, key, rule, level):
        spec = rule["levels"][level]
        row_id = scope + "|" + spec["key"]
        errors = set()
        checks = {}
        waiting = key == "buyoutPercent" and self.waiting
        if not self.proof.known and not waiting:
            errors.add(Issue("catalog", "catalog_unknown"))
        if rule["condition"] == "unknown":
            errors.add(Issue(key, "rule_unknown"))
        if not waiting:
            for source in spec["sources"]:
                if key == "buyoutPercent" and self.estimated_buyout and source == ORDERS:
                    continue
                error = self.proof.scope_issue(source)
                if error:
                    errors.add(Issue(source, error))
            if key == "buyoutPercent" and any(
                    nm not in self.proof.groups and fact.get("order_count") != 0
                    for nm, fact in (self.buyout or {}).items()):
                errors.add(Issue(key, "unexpected_sku"))
        if "SKU" in rule["levels"] or key == "weighted_search_position":
            checks = {n: self.aggregate_member(n, key, spec) for n in members}
            errors.update(i for c in checks.values() for i in c.issues)
        elif key == "avg_card_rating" and level == "GROUP":
            for n in members:
                error = self.proof.issue("card_rating", n)
                checks[n] = _failed("card_rating", error, n) if error else Check()
                errors.update(checks[n].issues)
        required = [n for n, c in checks.items() if c.required]
        actual = [n for n, c in checks.items() if c.required and not c.issues]
        note = "Ждём до " + self.due if waiting else ""
        if not errors and not waiting:
            present = number(self.values.get(row_id))
            optional = bool(checks) and not required
            if (rule["group"] == "stock" and self.proof.fbs_source != STOCK
                    and any(not c.required for c in checks.values())):
                # Even one verified omission leaves the exact aggregate unknown.
                if present:
                    errors.add(Issue(row_id, "stock_unconfirmed"))
                optional = True
            if spec["gap"] == "no_orders" and optional:
                note = ("Нет пар для расчёта выкупа." if key == "buyoutPercent" and self.estimated_buyout
                        else "Нет заказов за дату.")
            if row_id not in self.values or (not present and not optional):
                errors.add(Issue(row_id, "not_published"))
            if optional and present and not errors and (spec["gap"] in ("no_orders", "zero_quantity", "verified_absence")
                                                        or key in ("stock_total", INVENTORY_FBS_TOTAL_KEY)):
                errors.add(Issue(row_id, "zero_base"))
            if optional and not note and not present:
                note = "Для этого состава значение не требуется."
            if present and key == "buyoutPercent" and required:
                accepted = aggregate_buyout_percent(
                    (self.buyout[str(n)]["value"], self.buyout[str(n)]["order_count"]) for n in required)
                if (accepted.included_pair_count != len(required) or accepted.value is None
                        or abs(float(accepted.value) - self.values[row_id]) > 0.000001):
                    errors.add(Issue(row_id, "buyout_weight"))
            elif present and key == DISCOUNT and level == "GROUP" and self.proof.buyer_missing:
                # The producer withholds *all* aggregates for a partial answer.
                # Verify only a fully observed group against its signed operands.
                selected = self.proof.buyer_applicable.intersection(members)
                if not selected or selected != set(actual):
                    errors.add(Issue(row_id, "incomplete_calculation"))
                else:
                    amounts = [self.proof.fact(BUYER, n, DISCOUNT)["value"] for n in actual]
                    if abs(self.values[row_id] - sum(amounts) / len(amounts)) > 0.000001:
                        errors.add(Issue(row_id, "different_value"))
                    else:
                        note = f"В группе подтверждено {len(actual)} из {len(required)} SKU. Ответ по магазину неполный."
            elif present and not errors:
                fact = self.proof.calculation(spec, row_id, members)
                if not fact:
                    errors.add(Issue(row_id, "incomplete_calculation"))
                elif not _confirmed(self.values[row_id], fact):
                    errors.add(Issue(row_id, "different_value"))
                elif spec["scope"] == "economic" and fact.get("preliminary"):
                    note = "Предварительно. Подтверждена оценка всего количества."
        return row_id, Check(not waiting, frozenset(errors), note), required, actual


def _cell(rule, key, check, required, actual, labels):
    errors = sorted(check.issues)
    unknown = any(not i.nm_id for i in errors)
    missing = sorted({i.nm_id for i in errors if i.nm_id})
    waiting = check.note.startswith("Ждём до ")
    state = ("unknown_scope" if unknown else "partial" if errors else "waiting" if waiting else "complete")
    explanations = dict.fromkeys(
        labels.get(i.source.split("|")[-1], "Данные") + " — " + _MESSAGES[i.code] for i in errors)
    reason = " ".join(explanations) or check.note
    if missing:
        reason += " SKU " + ", ".join(map(str, missing[:12])) + ("…" if len(missing) > 12 else ".")
    return dict(role=rule["role"], deadline=rule["deadline"], applicable=True,
                condition=rule["condition"], required=check.required, required_nm_ids=required,
                received_nm_ids=actual, missing_nm_ids=missing, completeness_state=state,
                missing_sku_count=None if unknown else len(missing), quality_reason=reason,
                sources=rule["levels"][key]["sources"], reasons=[i.public() for i in errors])


def _source_details(receipt):
    fields = ("column_date", "source_as_of_date", "source_observed_at", "source_fetched_at",
              "requested_nm_ids", "received_nm_ids", "missing_nm_ids", "version",
              "response_complete", "fresh", "reason", "status_kind", "fbs_version", "source_digest",
              "catalog_version", "scope_version", "metric_times", "reconciled", "day_reconciliation",
              "pagination", "verification_version", "observation_version", "campaign_roster_version",
              "campaign_activity_versions", "omitted_campaign_ids", "attempt")
    details = {k: receipt[k] for k in fields if k in receipt}
    facts = receipt.get("facts")
    if isinstance(facts, dict):
        reasons = {f"SKU:{nm}|{key}": fact["reason"] for nm, row in facts.items() if isinstance(row, dict)
                   for key, fact in row.items() if isinstance(fact, dict) and fact.get("reason")}
        if reasons:
            details["fact_reasons"] = reasons
    return details


def evaluate_day(context, *, values, today, buyout=None, spend_issues=None, presentations=None):
    """The input is a full, unfiltered publication indexed by existing row_id.

    A complete *coverage* result is not a publication acknowledgement. Never
    supply a page subset to the day decision. Buyout weights come from the
    separately admitted D+6 observation, independent of original order counts.
    """
    day = _Day(context, values, today, buyout, spend_issues or {}, presentations)
    proof = day.proof
    groups = {"TOTAL": sorted(proof.catalog)}
    for n in sorted(proof.catalog):
        group = proof.groups.get(str(n))
        if group:
            groups.setdefault("GROUP:" + group, []).append(n)
    if not proof.known:
        for rid in values:
            if rid.startswith("GROUP:"):
                groups.setdefault(rid.split("|", 1)[0], [])
    cells = {}
    labels = context["rules"].get("labels", {})
    parts = {"main": set(), "finance": set()}
    counts = Counter()
    for policy in day.policies.values():
        role = policy["role"]
        levels = policy["levels"]
        if not levels or role == "unknown":
            continue
        key = (levels.get("SKU") or levels["TOTAL"])["key"]
        if role == "reference" and key in ("combined_spp", "guest_spp"):
            # These two reference rows carry their own dated slot coverage.
            # No guest observation can satisfy the authenticated obligation.
            continue
        if role in parts:
            counts[policy["group"]] += 1
            for source in {s for spec in levels.values() for s in spec["sources"]}:
                if proof.scope_issue(source):
                    parts[role].add(Issue(source, proof.scope_issue(source)))
            expected = ({"TOTAL"} if key == "fin_storage_fee_total" else
                        {"SKU"} if key == "buyer_wallet_price_rub" else
                        {"TOTAL", "GROUP"} if key == "weighted_search_position" else {"TOTAL", "GROUP", "SKU"})
            if set(levels) != expected:
                parts[role].add(Issue(key, "directory_incomplete"))
        if "SKU" in levels:
            for nm in groups["TOTAL"]:
                result = day.check(nm, key)
                required = [nm] if result.required else []
                cells[f"SKU:{nm}|{key}"] = _cell(policy, "SKU", result, required,
                                                [] if result.issues else required, labels)
                if role in parts:
                    parts[role].update(result.issues)
        for scope, members in groups.items():
            level = "TOTAL" if scope == "TOTAL" else "GROUP"
            if level not in levels:
                continue
            row_id, result, required, received = day.aggregate(scope, members, key, policy, level)
            cells[row_id] = _cell(policy, level, result, required, received, labels)
            if role in parts:
                parts[role].update(result.issues)

    # Contract minima from the approved inventory. A missing family cannot
    # disappear from the check just because a registry or rollout omitted it.
    for group, minimum in dict(funnel=9, search=5, ads=12, prices=3, stock=3 + len(proof.facilities),
                               capital=22, economy=3, finance=6).items():
        if counts[group] < minimum:
            parts["finance" if group == "finance" else "main"].add(Issue(group, "directory_incomplete"))
    if not proof.facilities:
        parts["main"].add(Issue(STOCK, "no_facilities"))
    return dict(date=day.day, catalog_version=context["catalog_version"], rules_version=context["rules"]["version"],
                catalog_known=proof.known,
                scope_version=context.get("scope_version"),
                source_details={k: _source_details(v) for k, v in context["sources"].items()},
                source_versions={k: v.get("version") for k, v in context["sources"].items()},
                cells=cells, parts={name: dict(coverage_complete=not issues,
                    missing_nm_ids=sorted({i.nm_id for i in issues if i.nm_id}),
                    unknown_scope=any(not i.nm_id for i in issues),
                    reasons=[i.public() for i in sorted(issues)]) for name, issues in parts.items()})


def coverage_operands(by_date, requested):
    """Keep the dated operand closure of a page, including its hidden SKU."""
    included = set(requested)
    for context in by_date.values():
        lookup = {(level, spec["key"]): rule for rule in context["rules"]["policies"].values()
                  for level, spec in rule["levels"].items()}
        pending = list(requested)
        seen = set()
        while pending:
            rid = pending.pop()
            if rid in seen or "|" not in rid:
                continue
            seen.add(rid)
            scope, key = rid.split("|", 1)
            level = scope.split(":", 1)[0]
            rule = lookup.get((level, key))
            if not rule:
                continue
            levels = rule["levels"]
            inputs = list(levels[level]["inputs"])
            if levels[level]["scope"] == "economic" and context.get("proxy_v4"):
                inputs.append("our_wb_unit_cost_rub")
            if level != "SKU" and "SKU" in levels and key != "weighted_price_seller_discounted":
                inputs.append(levels["SKU"]["key"])
            if key == "buyoutPercent":
                inputs.append("orderCount")
            if key in ("orderCount", "orderSum"):
                inputs.append("orderSum" if key == "orderCount" else "orderCount")
            if key == "position_avg":
                inputs.extend(("views_current", "orders_current", "orderCount"))
            if inputs == ["facilities"]:
                inputs = [INVENTORY_FBS_FACILITY_PREFIX + f for f in context["facilities"]]
            members = [scope] if level == "SKU" else [f"SKU:{n}" for n in context["fact_nm_ids"]
                if level == "TOTAL" or context["groups"].get(str(n)) == scope[6:]]
            for target in members:
                pending.extend(target + "|" + dep for dep in inputs if dep != "facilities")
        included.update(seen)
    return frozenset(included)


def apply_day_coverage(rows, *, by_date, today, compact_operands=None, buyout_by_date=None):
    """Last presentation pass for both the web contract and native history."""
    if not by_date:
        return rows
    presentations = {row.row_id: dict(row.presentation_by_date) for row in rows}
    for day, context in by_date.items():
        if context.get("day") != day:
            continue
        values = {rid: raw["values_by_date"].get(day) for rid, raw in (compact_operands or {}).items()}
        values.update({row.row_id: row.values_by_date.get(day) for row in rows})
        # verified_presentation can independently reject the day's spend. Preserve
        # that verdict for the SKU, its aggregates and economic dependencies.
        codes = {reason: code for code, reason in SPEND_ISSUES.items()}
        spend_issues = {}
        total = "TOTAL|avg_" + DISCOUNT
        discount_cells = {rid: data for rid, data in presentations.items() if rid.endswith("|avg_" + DISCOUNT)}
        if total not in discount_cells:
            discount_cells[total] = (compact_operands or {}).get(total, {}).get("presentation_by_date", {})
        for nm in context["fact_nm_ids"]:
            rid = f"SKU:{nm}|{DISCOUNT}"
            discount_cells[rid] = presentations.get(
                rid, (compact_operands or {}).get(rid, {}).get("presentation_by_date", {}))
            rid = f"SKU:{nm}|ads_sum"
            by_day = presentations.get(rid, (compact_operands or {}).get(rid, {}).get("presentation_by_date", {}))
            info = by_day.get(day, {})
            reason = info.get("quality_reason")
            if info.get("source") == "ads_partial_observed_v1" and reason in codes:
                spend_issues[nm] = codes[reason]
        decision = evaluate_day(context, values=values, today=today, buyout=(buyout_by_date or {}).get(day),
                                spend_issues=spend_issues, presentations=discount_cells)
        proxy = context.get("proxy_v4")
        scopes = proxy.get("scopes") if isinstance(proxy, dict) else None
        excluded = {k for identity, policy in context["rules"]["policies"].items()
                    if policy["role"] == "retired" for k in identity.split("::")[1:]}
        sku_metrics = {p["levels"]["SKU"]["key"] for p in context["rules"]["policies"].values()
                       if "SKU" in p["levels"]}
        for rid, presentation in presentations.items():
            check = decision["cells"].get(rid)
            scope, key = rid.split("|", 1)
            if key in ("combined_spp", "guest_spp", "avg_combined_spp", "avg_guest_spp"):
                continue
            if (key in excluded or (scope.startswith("GROUP:") and key == "fin_storage_fee_total")
                    or (scope.startswith("SKU:") and key == "card_rating")):
                presentation[day] = dict(presentation.get(day, {}), completeness_state="", missing_sku_count=0)
                continue
            if not check:
                if not scope.startswith("SKU:") or key not in sku_metrics:
                    continue
                if decision["catalog_known"]:
                    # This row belongs to a different date's catalog, e.g. a later arrival.
                    presentation[day] = dict(presentation.get(day, {}), completeness_state="", missing_sku_count=0)
                    continue
                # Invalidate stale presentation without inferring candidates from visible rows.
                check = dict(completeness_state="unknown_scope", missing_sku_count=None,
                             quality_reason=_MESSAGES["catalog_unknown"])
            info = dict(presentation.get(day, {}))
            state = check["completeness_state"]
            if (state == "complete" and scope.startswith("GROUP:") and isinstance(scopes, dict)
                    and isinstance(scopes.get(scope), dict) and key in scopes[scope].get("values", {})):
                from packages.application.metric_day_proxy import group_matches
                if not group_matches(proxy, scope, info):
                    state = "unknown_scope"
                    check = dict(check, missing_sku_count=None, quality_reason=_MESSAGES["incomplete_calculation"])
                elif scopes[scope]["preliminary"] and number(values.get(rid)):
                    info.update(quality_state="preliminary", quality_label="Предварительно", tone="warning")
            legacy_warning = info.get("completeness_state") in ("partial", "unknown_scope")
            info.update(completeness_state=state, missing_sku_count=check["missing_sku_count"],
                        metric_day_rule=decision["rules_version"])
            if check["quality_reason"]:
                info["quality_reason"] = check["quality_reason"]
            if state in ("partial", "unknown_scope"):
                info["tone"] = "warning"
                if key in (DISCOUNT, "avg_" + DISCOUNT):
                    reason = check["quality_reason"]
                    if key != DISCOUNT and state == "partial":
                        reason = (f"Подтверждено {len(check['received_nm_ids'])} из "
                                  f"{len(check['required_nm_ids'])} SKU. " + reason)
                    info.update(reason=reason, quality_reason=reason)
                    if number(values.get(rid)):
                        info.update(state="unconfirmed", quality_state="partial")
            elif (legacy_warning and info.get("source") == "ads_partial_observed_v1"
                  and state == "complete" and ADS in check.get("sources", [])):
                reason = check["quality_reason"] or "Проверены все обязательные данные за день."
                info.update(reason=reason, quality_reason=reason, quality_state="exact", tone="neutral")
                if number(values.get(rid)):
                    info["state"] = "available"
            elif legacy_warning and (info.get("source") == "native_reporting_group_v1"
                                     or info.get("metric_scope_evidence") or key in (
                                         "weighted_price_seller_discounted", "weighted_search_position")):
                reason = check["quality_reason"] or "Проверены все обязательные данные за день."
                info.update(reason=reason, quality_reason=reason)
                if info.get("quality_state") == "partial" and number(values.get(rid)):
                    info.update(state="available", tone="neutral", quality_state="exact")
            presentation[day] = info
    return [replace(row, presentation_by_date=presentations[row.row_id]) for row in rows]
