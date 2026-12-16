"""Read-only logical catalog shared with the two Web Vitrina presentation surfaces."""
from collections import Counter
from collections.abc import Iterable

from packages.application import sheet_vitrina_v1_authenticated_buyer as buyer
from packages.application import promo_observations as promo
from packages.application.sheet_vitrina_v1_archived_metrics import ARCHIVED_PUBLIC_METRIC_KEYS
from packages.application.sheet_vitrina_v1_sku_actions import ADVERTISING_BID_CHANGE_RUB_METRIC_KEY
from packages.application.sheet_vitrina_v1_inventory_planning import INVENTORY_FBS_FACILITY_PREFIX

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
    "ctr": ("funnel", "Воронка WB · открытия карточки / показы в выдаче."),
    "buyoutPercent": ("funnel", "Воронка WB · процент выкупа. В итоге вес товара равен числу заказов."),
    "addToCartConversion": ("funnel", "Воронка WB · добавления в корзину / открытия. В итоге отношение сумм."),
    "cartToOrderConversion": ("funnel", "Воронка WB · заказы / добавления в корзину. В итоге отношение сумм."),
    "weighted_search_position": ("search", "Поиск WB и заказы · сумма позиций с весом по заказанным единицам / все единицы."),
    "ctr_current": ("search", "Поиск WB · CTR по SKU, в итоге среднее с весом по показам."),
    "position_avg": ("search", "Поиск WB · средняя позиция SKU. В итоге среднее по товарам с позицией."),
    "price_seller_discounted": ("prices", "Итого и группы с 14.09.2026 · сумма заказов / количество единиц. Ранее средняя цена продавца с весом по заказам. SKU · цена продавца после скидки из API WB."),
    "buyer_wallet_price_rub": ("prices", "Бот покупателя WB · цена с кошельком после входа."),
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
                           compatible=active, archivable=group != "other", default=default_display(t or s, total)))
    return sorted(result, key=lambda row: (list(GROUPS).index(row["group"]) if row["group"] in GROUPS
                                          else len(GROUPS), row["name"].casefold()))


def default_display(key, total):
    if key in {"total_orders_current", "avg_position_avg", "weighted_search_position"} and "avg_ctr_current" in total:
        return "collapsed"
    if key.removeprefix("total_").startswith(INVENTORY_FBS_FACILITY_PREFIX):
        return "hidden"
    return "collapsed" if key.startswith(("wb_stock_", "total_wb_stock_")) else "shown"


def catalog(runtime, history_root):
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
        state = runtime.load_current_state(read_only=True)
        options = []
        for m in _effective_web_vitrina_metrics(state.metrics_v2):
            if m.enabled and m.show_in_data and m.metric_key not in FUNNEL_DUPLICATE_VIEW_METRIC_KEYS:
                options.append(dict(value=m.metric_key, label=m.label_ru, scope_group_id=m.scope.lower()))
                if m.metric_key in {"ctr", "buyoutPercent"} and m.scope == "SKU":
                    options.append(dict(options[-1], scope_group_id="total"))
    return logical_catalog(options, WEB_VITRINA_SOURCE_METRIC_KEYS, WEB_VITRINA_ACTIVITY_ITEM_COPY)
