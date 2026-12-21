"""Read-only logical catalog shared with the two Web Vitrina presentation surfaces."""
from collections import Counter
from collections.abc import Iterable

from packages.application import sheet_vitrina_v1_authenticated_buyer as buyer
from packages.application import promo_observations as promo
from packages.application.sheet_vitrina_v1_archived_metrics import (
    ARCHIVED_PUBLIC_METRIC_KEYS, RETIRED_REGIONAL_METRIC_KEYS,
)
from packages.application.sheet_vitrina_v1_sku_actions import ADVERTISING_BID_CHANGE_RUB_METRIC_KEY
from packages.application.sheet_vitrina_v1_inventory_planning import (
    INVENTORY_FBS_FACILITY_PREFIX, INVENTORY_FBS_TOTAL_KEY, INVENTORY_WB_TOTAL_KEY,
    inventory_planning_facility_metric_key, inventory_planning_total_metric_key,
)

GROUPS = {
    "funnel": "Заказы и воронка", "search": "Поиск", "ads": "Реклама", "prices": "Цены и СПП",
    "promo": "Акции", "stock": "Остатки", "capital": "Товарный капитал и себестоимость",
    "finance": "Финансы WB", "economy": "Экономика", "rating": "Рейтинги",
}
# Before 0275 the published history can still carry the older hidden price rows.
# Its current availability policy takes precedence as soon as it is present.
RETIRED = ARCHIVED_PUBLIC_METRIC_KEYS | {"spp", ADVERTISING_BID_CHANGE_RUB_METRIC_KEY} | getattr(
    buyer, "HIDDEN_BUYER_ROWS", {buyer.AUTHENTICATED_SPP_METRIC_KEY, buyer.NONWALLET_PRICE_METRIC_KEY,
                                "avg_spp", "seller_price_change_rub", "buyer_price_rub", "spp_proxy", "avg_spp_proxy"})
COMPATIBLE = frozenset({"views_current", "orders_current", "ctr_current", "position_avg",
                        "view_count", "open_card_count", "cartCount", "addToWishlistCount"})
GROUP_BY_SOURCE = {
    "seller_funnel_snapshot": "funnel", "sales_funnel_history": "funnel", "web_source_snapshot": "search",
    "prices_snapshot": "prices", "wb_buyer_authenticated": "prices", "sf_period": "stock", "ads_bids": "ads",
    "ads_compact": "ads", "fin_report_daily": "finance", "stocks": "stock", "promo_by_price": "promo",
    "card_rating": "rating",
}
DESCRIPTIONS = {
    "search_vnt": ("search", "Весь поиск WB, включая продвижение. Заказы из поиска / показы в поиске × 1 000. "
                   "В группах и итоге делим суммы по одним и тем же SKU. Без показов или данных ставим прочерк."),
    "ads_search_vnt": ("ads", "Поисковая реклама CPM. Прямые заказы самого артикула / его рекламные показы "
                       "в поиске × 1 000. Исключаем рекомендации, CPC и заказы других товаров. "
                       "В группах и итоге делим суммы. Без показов или данных ставим прочерк."),
    "ctr": ("funnel", "Воронка WB · открытия карточки / показы в выдаче."),
    "buyoutPercent": ("funnel", "Воронка WB · процент выкупа. В итоге вес товара равен числу заказов."),
    "addToCartConversion": ("funnel", "Воронка WB · добавления в корзину / открытия. В итоге отношение сумм."),
    "cartToOrderConversion": ("funnel", "Воронка WB · заказы / добавления в корзину. В итоге отношение сумм."),
    "weighted_search_position": ("search", "Поиск WB и заказы · сумма позиций с весом по заказанным единицам / все единицы."),
    "ctr_current": ("search", "Поиск WB · CTR по SKU, в итоге среднее с весом по показам."),
    "position_avg": ("search", "Поиск WB · средняя позиция SKU. В итоге среднее по товарам с позицией."),
    "price_seller_discounted": ("prices", "Итого и группы с 14.09.2026 · сумма заказов / количество единиц. Ранее средняя цена продавца с весом по заказам. SKU · цена продавца после скидки из API WB."),
    "buyer_wallet_price_rub": ("prices", "Бот покупателя WB · цена с кошельком после входа."),
    "guest_spp": ("prices", "Гость WB · разница цены продавца и цены без кошелька в долях цены продавца."),
    "combined_spp": ("prices", "Сначала СПП с авторизацией. При пропуске используем гостевую цену и медианную поправку по артикулу за пять дней. Знак ≈ означает оценку."),
    "effective_nonwallet_discount": ("prices", "API WB и бот покупателя · (цена продавца − цена без кошелька) / цена продавца. В итоге среднее по SKU."),
    "ads_drr": ("ads", "Расход по кампаниям WB / сумма всех заказов из воронки."),
    "ads_drr_attributed": ("ads", "Рекламная статистика WB · расход / рекламная выручка."),
    "ads_cpc": ("ads", "Реклама WB · расход / клики по SKU. Итого и группы · отношение сумм."),
    "ads_cr": ("ads", "Реклама WB · заказы / клики по SKU. Итого и группы · отношение сумм."),
    "ads_ctr": ("ads", "Реклама WB · клики / показы по SKU. Итого и группы · отношение сумм."),
    "ads_bid_search": ("ads", "API рекламы WB · замер ставки в поиске. В итоге среднее по замерам."),
    "feedbackRating": ("rating", "Периодная аналитика WB · рейтинг по отзывам."),
    "card_rating": ("rating", "Рейтинг карточки из воронки WB. В группе расчёт по звёздам, в магазине официальный рейтинг продавца WB."),
    "stock_total": ("stock", "Физический остаток на складах WB + доступный остаток FBS."),
    "inventory_wb_total_qty_v1": ("stock", "Снимок остатков складов WB за дату."),
    "inventory_fbs_total_qty_v1": ("stock", "Сумма доступных остатков складов FBS за дату."),
    "our_wb_unit_cost_rub": ("capital", "Учёт поставок WB · стоимость остатков / количество единиц."),
    "sales_without_cost_rub": ("economy", "Дневной отчёт WB. Сумма продаж без оценки себестоимости, без возвратов. Нажмите на ячейку для разбивки. Справочно, на закрытие дня не влияет."),
    promo.MATCH: ("promo", "Акции WB и цена продавца · один SKU при совпадении хотя бы с одной акцией. Соответствие цене не подтверждает участие."),
    promo.COUNT: ("promo", "Акции WB и цена продавца · количество подходящих пар товара и акции."),
    promo.PRICE: ("promo", "Выгрузка WB · наибольшая цена входа для товара. В итоге среднее по SKU с предложениями, включая пока не подходящие по цене."),
}


# Extend the existing logical row. Level keys here are the public metric IDs,
# including the special pairs which do not use a total_ prefix.
DEADLINES = {
    "main": "Цикл 05:00 следующего дня по Тбилиси",
    "finance": "По готовности отчёта WB, контроль в 18:00 следующего дня",
    "deferred": "Через шесть календарных дней",
    "reference": "По готовности",
    "retired": "Вне проверки",
    "unknown": "Требуется сверка",
}
RATIOS = {
    "ctr": ("open_card_count", "view_count"),
    "addToCartConversion": ("cartCount", "open_card_count"),
    "cartToOrderConversion": ("orderCount", "cartCount"),
    "ads_ctr": ("ads_clicks", "ads_views"),
    "ads_cr": ("ads_orders", "ads_clicks"),
    "ads_cpc": ("ads_sum", "ads_clicks"),
    "ads_drr": ("ads_sum", "orderSum"),
    "ads_drr_attributed": ("ads_sum", "ads_sum_price"),
}


def day_policy(sku, total, group):
    """The same policy is displayed in the directory and frozen for the day."""
    key = sku or total
    role, scope, gap, inputs = "main", "all", "", ()
    order, search = "sales_funnel_history", "web_source_snapshot"
    sources = ()
    if key in RETIRED_REGIONAL_METRIC_KEYS or key in {"proxy_profit_3_rub", "proxy_margin_3_pct"}:
        role, scope = "retired", "none"
    elif key == "buyoutPercent":
        role, scope, sources, gap = "deferred", "ordered", (order,), "no_orders"
    elif key in {"orderCount", "orderSum"}:
        sources, gap = (order,), "no_orders_in_full_report"
    elif key in {"search_vnt", "ads_search_vnt"}:
        # Finished-history projections never add a new blocking source to day closure.
        role, gap = "reference", "zero_denominator"
        if key == "search_vnt":
            sources, scope, inputs = (search,), "active", ("orders_current", "views_current")
        else:
            sources, scope, inputs = ("wb_fullstats_v4",), "campaigns", ("search_cpm_direct_orders", "search_cpm_direct_views")
    elif key in RATIOS:
        inputs = RATIOS[key]
        if key.startswith("ads_"):
            sources = ("ads_compact", order) if key == "ads_drr" else ("ads_compact",)
            scope, gap = "campaigns", "zero_denominator"
        else:
            sources = ("seller_funnel_snapshot", order) if key == "ctr" else (order,)
            scope, gap = "active", "verified_ctr" if key == "ctr" else "both_zero"
    elif key in COMPATIBLE:
        scope, gap = "active", "inactive"
        sources = ((search,) if group == "search" else
                   ("seller_funnel_snapshot",) if key == "view_count" else (order,))
        if key == "ctr_current":
            inputs, gap = ("views_current",), "zero_impressions"
    elif key == "weighted_search_position":
        sources, inputs, scope, gap = (search, order), ("orderCount", "position_avg"), "ordered", "no_orders"
    elif key == "ads_bid_search":
        sources, scope, gap = ("ads_bids",), "bids", "no_campaign"
    elif group == "ads":
        sources, scope, gap = ("ads_compact",), "campaigns", "verified_inactive_campaign"
    elif key in {"guest_spp", "combined_spp"}:
        role, scope, gap = "reference", "active", "inactive"
        sources = ("wb_buyer_guest", "prices_snapshot")
        if key == "combined_spp":
            sources += ("wb_buyer_authenticated",)
    elif group == "prices":
        scope, gap = "active", "inactive"
        sources = (("prices_snapshot",) if key == "price_seller_discounted" else ("wb_buyer_authenticated",))
        if key == "effective_nonwallet_discount":
            sources += ("prices_snapshot",)
    elif group == "promo":
        role, sources = "reference", ("promo_by_price",)
        if key == promo.PRICE:
            gap = "no_offer"
    elif group == "stock":
        sources = ("stocks",)
        if key == "stock_total":
            inputs = (INVENTORY_WB_TOTAL_KEY, INVENTORY_FBS_TOTAL_KEY)
        elif key == INVENTORY_FBS_TOTAL_KEY:
            inputs = ("facilities",)
        elif key.startswith(INVENTORY_FBS_FACILITY_PREFIX):
            gap = "verified_absence"
    elif group == "capital":
        sources = ("own_product_capital",)
        if key == "our_wb_unit_cost_rub":
            sources, gap = ("stocks",), "zero_quantity"
        elif key.endswith("_unit_cost_rub") or key == "own_avg_product_cost_rub":
            base = "own_total_product" if key == "own_avg_product_cost_rub" else key.removesuffix("_unit_cost_rub")
            inputs, gap = (base + "_qty", base + "_capital_rub"), "zero_quantity"
        elif key.endswith("_capital_rub"):
            inputs = (key.removesuffix("_capital_rub") + "_qty",)
    elif group == "finance":
        role, sources, scope = "finance", ("fin_report_daily",), "operations"
    elif key == "sales_without_cost_rub":
        role, sources, scope = "reference", ("fin_report_daily",), "operations"
    elif group == "economy":
        sources, scope, gap = (order, "ads_compact", "own_product_capital"), "economic", "no_activity"
        inputs = ("orderCount", "orderSum", "ads_sum") if key == "proxy_profit_4_rub" else ("proxy_profit_4_rub",)
    elif group == "rating":
        role, sources = "reference", ("sf_period",) if key == "feedbackRating" else ("card_rating",)
    else:
        role = "unknown"

    deadline = DEADLINES[role]
    if group == "stock" and role == "main":
        deadline += " · снимок за день с 20:00 до 23:00, не включая 23:00"
    elif key == "ads_bid_search":
        deadline += " · последний полный замер до 23:00"
    elif group == "prices":
        deadline += " · замер SKU за сам день"
    elif group == "rating":
        deadline = "Раз в сутки"
    detail = dict(sources=list(sources), scope=scope, gap=gap, inputs=list(inputs))
    levels = {}
    if role != "retired":
        if sku and key != "card_rating":
            levels["SKU"] = dict(detail, key=sku)
        if total:
            if key == "price_seller_discounted":
                detail = dict(sources=[order], scope="ordered", gap="no_orders", inputs=["orderCount", "orderSum"])
            levels["TOTAL"] = dict(detail, key=total)
            # Storage is an unallocated account charge. Its group row is a placeholder.
            if key != "fin_storage_fee_total":
                levels["GROUP"] = dict(detail, key=total)
    return dict(role=role, deadline=deadline, levels=levels)


def source_info(key, source_map, names):
    if key in DESCRIPTIONS:
        return DESCRIPTIONS[key]
    if key.startswith(INVENTORY_FBS_FACILITY_PREFIX):
        return "stock", "Снимок FBS · доступное количество на выбранном складе."
    if key.startswith("own_"):
        if "cost_rub" in key:
            return "capital", "Учёт движения товара · стоимость / количество единиц на соответствующих этапах."
        if "capital_rub" in key:
            return "capital", "Документы поставок и склада · сумма оценок партий на соответствующих этапах."
        return "capital", "Учёт движения товара · количество по документам и остаткам этапов."
    if key.startswith("proxy_"):
        version = "V3" if "_3_" in key else "V4"
        if "per_unit" in key:
            return "economy", "Расчёт V4 · прибыль / ожидаемое число выкупленных единиц."
        if "margin" in key:
            return "economy", f"Расчёт {version} · прибыль / ожидаемая выручка с учётом выкупа."
        return "economy", f"Расчёт {version} · заказы, выкуп, реклама, себестоимость и расходы по параметрам {version}."
    source = source_map.get(key)
    if source in GROUP_BY_SOURCE:
        return GROUP_BY_SOURCE[source], names.get(source, {}).get("label_ru", source) + " · данные WB за дату."
    return "other", "Не удалось подтвердить источник. Архивирование недоступно."


def aliases(key):
    """Same one-to-one matching as buildMetricPresentationModel, including non-prefix pairs."""
    queue = [key]
    if key == "weighted_price_seller_discounted":
        queue.append("price_seller_discounted")
    seen = set()
    while queue:
        value = queue.pop()
        if value in seen:
            continue
        seen.add(value)
        for value2 in (value.removeprefix("total_"), value.removeprefix("avg_"), value.removesuffix("_total")):
            if value2 != value:
                queue.append(value2)
    return seen


def logical_catalog(options: Iterable[dict], source_metrics, names):
    by_source = {key: source for source, keys in source_metrics.items() for key in keys}
    total, sku = {}, {}
    for option in options:
        key = option["value"]
        if key in RETIRED or not option.get("scope_group_id"):
            continue
        (total if option["scope_group_id"] == "total" else sku)[key] = option["label"]
    choices = {k: aliases(k) & sku.keys() for k in total}
    uses = Counter(key for keys in choices.values() for key in keys)
    pairs = {t: next(iter(keys)) for t, keys in choices.items() if len(keys) == 1 and uses[next(iter(keys))] == 1}
    ids = [(t, pairs.get(t, "")) for t in total] + [("", s) for s in sku if s not in pairs.values()]
    result = []
    for t, s in ids:
        key = s or t
        group, source = source_info(key, by_source, names)
        label = total[t] if t else sku[s]
        if key == promo.MATCH:
            label = promo.MATCH_LABEL
        elif key == "ctr":
            label = "Открытия / показы выдачи, %"
        elif key in {"ads_sum", "ads_sum_price"} and "₽" not in label:
            label += ", ₽"
        logical = f"pair::{t}::{s}" if t and s else f"total::{t}" if t else f"sku::{s}"
        active = bool(s and s in COMPATIBLE)
        result.append(dict(id=logical, name=label, total=t, sku=s, source=source, group=group,
                           policy=day_policy(s, t, group),
                           compatible=active, archivable=group != "other", default=default_display(t or s, total)))
    return sorted(result, key=lambda row: (list(GROUPS).index(row["group"]) if row["group"] in GROUPS
                                          else len(GROUPS), row["name"].casefold()))


def default_display(key, total):
    if key in {"total_orders_current", "avg_position_avg", "weighted_search_position"} and "avg_ctr_current" in total:
        return "collapsed"
    if key.removeprefix("total_").startswith(INVENTORY_FBS_FACILITY_PREFIX):
        return "hidden"
    return "collapsed" if key.startswith(("wb_stock_", "total_wb_stock_")) else "shown"


def catalog(runtime, history_root, *, state=None, facilities=None):
    from packages.application.registry_upload_http_entrypoint import (
        WEB_VITRINA_SOURCE_METRIC_KEYS, WEB_VITRINA_ACTIVITY_ITEM_COPY,
    )
    if history_root is not None:
        from packages.application.web_vitrina_history_store import HistoryStore
        from packages.application.web_vitrina_history_http_read import history_metric_options
        store = HistoryStore(history_root)
        options = history_metric_options(store.read_catalog(store.edition()["catalog"]), split_scopes=True)
    else:
        from packages.application.sheet_vitrina_v1_web_vitrina import (
            _effective_web_vitrina_metrics, FUNNEL_DUPLICATE_VIEW_METRIC_KEYS,
        )
        if state is None:
            state = runtime.load_current_state(read_only=True)
        options = []
        for m in _effective_web_vitrina_metrics(state.metrics_v2):
            if m.enabled and m.show_in_data and m.metric_key not in FUNNEL_DUPLICATE_VIEW_METRIC_KEYS:
                options.append(dict(value=m.metric_key, label=m.label_ru, scope_group_id=m.scope.lower()))
                if m.metric_key in {"ctr", "buyoutPercent"} and m.scope == "SKU":
                    options.append(dict(options[-1], scope_group_id="total"))
        if facilities is not None:
            # Inventory components are added by the presentation layer, not in the registry.
            stock = {INVENTORY_WB_TOTAL_KEY: "Остатки WB", INVENTORY_FBS_TOTAL_KEY: "Остатки FBS"}
            stock.update({inventory_planning_facility_metric_key(f): "Остатки FBS · " + f for f in facilities})
            for key, label in stock.items():
                for level, value in (("sku", key), ("total", inventory_planning_total_metric_key(key))):
                    options.append(dict(value=value, label=label, scope_group_id=level))
    return logical_catalog(options, WEB_VITRINA_SOURCE_METRIC_KEYS, WEB_VITRINA_ACTIVITY_ITEM_COPY)
