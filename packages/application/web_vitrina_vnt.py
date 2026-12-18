"""VNT presentation over immutable history. GET never calls WB or recalculates a day."""
from copy import deepcopy
import json
import re

from packages.application.web_vitrina_history_compiler import digest
from packages.application.web_vitrina_history_store import HistoryUnavailable

SEARCH = "search_vnt"
ADS = "ads_search_vnt"
LABELS = {SEARCH: "ВНТ общий", ADS: "ВНТ рекламный"}
ANCHORS = {"orders_current": SEARCH, "ads_orders": ADS}
REVISION = re.compile("[0-9a-f]{64}")
EMPTY = "pending"
SCHEMA = "vnt_search_cpm_v1"
DAY_LIMIT = 2 * 1024 * 1024
VERSION_LIMIT = 256 * 1024


def directory(history):
    # Outside HistoryStore's recursively budgeted immutable object tree.
    return history.with_name(history.name + "-vnt")


def display_catalog(catalog):
    """Use the same identities for initial filters, lazy pages and the directory."""
    rows, order, projected = dict(catalog["rows"]), [], {}
    for rid in catalog.get("order", catalog["rows"]):
        order.append(rid)
        parent, _, source = rid.partition("|")
        anchor = source.removeprefix("total_")
        if anchor not in ANCHORS:
            continue
        key = ANCHORS[anchor]
        metric = ("total_" if source != anchor else "") + key
        identity = parent + "|" + metric
        if identity in rows:
            continue
        row = deepcopy(rows[rid])
        row["row_id"] = identity
        row.setdefault("filter_tokens", {})["metric_key"] = [metric]
        for name, value in (("metric_key", metric), ("metric_label", LABELS[key])):
            row["values"][name] = [value, value, *row["values"][name][2:]]
        rows[identity] = row
        order.append(identity)
        projected[identity] = rid
    return {**catalog, "order": order, "rows": rows}, projected


def _read(directory, key, limit):
    if not isinstance(key, str) or not REVISION.fullmatch(key):
        raise ValueError("invalid VNT object")
    path = directory / (key + ".json")
    if path.stat().st_size > limit:
        raise ValueError("oversize VNT object")
    value = json.loads(path.read_bytes())
    if digest(value) != key or value["schema"] != SCHEMA:
        raise ValueError("invalid VNT digest")
    return value


def manifest(root, revision=None):
    if revision is None:
        pointer = root / "current.json"
        revision = json.loads(pointer.read_bytes())["revision"] if pointer.exists() else EMPTY
    if revision == EMPTY:
        return EMPTY, {}
    return revision, _read(root / "versions", revision, VERSION_LIMIT)["days"]


def read_day(root, key):
    return _read(root / "days", key, DAY_LIMIT)


def _blank(reason):
    return [None, "—", "number", "number_default", "renderer:number:number_default",
            "unavailable", "muted", reason, "missing", "Нет расчёта", reason,
            "unknown_scope", None, "", "", ""]


def _cell(record, metric, scope):
    source = record.get(metric)
    if source is None:
        return _blank("Ожидаем детализацию поисковой рекламы CPM от WB.")
    entry = source.get(scope)
    if entry is None:
        return _blank("Нет подтверждённых показов и заказов за эту дату.")
    orders, views, rate, partial = entry
    if not views:
        cell = _blank("В поиске нет показов. ВНТ не определён.")
        cell[8:10] = ["undefined", "Нет показов"]
        cell[11:13] = ["partial", None] if partial else ["complete", 0]
        return cell
    note = f"{orders} зак. / {views} показов × 1 000."
    if metric == ADS:
        note += " По наблюдаемым кампаниям CPM. Полный состав за дату не подтверждён."
        if scope in record.get("retained", ()):
            note += " Сохранено предыдущее наблюдение из-за неполного ответа WB."
    elif partial:
        note += " По доступным данным, охват неполный."
    return [rate, f"{rate:.1f}".replace(".", ","), "number", "vnt_one_decimal",
            "renderer:number:number_default", "unconfirmed" if partial else "available", "", note,
            "partial" if partial else "exact",
            "Неполные данные" if partial else "", note, "partial" if partial else "complete", None, "", "", ""]


class VntProjection:
    """Pin one publication across catalog, totals and all paginated SKU blocks."""

    def __init__(self, history_root, revision=None):
        self.root = directory(history_root)
        try:
            self.revision, self.days = manifest(self.root, revision)
        except (OSError, ValueError, KeyError, TypeError):
            if revision is not None:
                raise HistoryUnavailable("snapshot_expired") from None
            self.revision, self.days = EMPTY, {}

    def select(self, catalog, members):
        visible, self.projected = display_catalog(catalog)
        members.update(rid for rid, anchor in self.projected.items() if anchor in members)
        return visible

    def cells(self, day, object_id, catalog_id, ids):
        if not ids:
            return {}
        record = None
        if day in self.days:
            try:
                value = read_day(self.root, self.days[day])
                if (value["date"], value["object"], value["catalog"]) == (day, object_id, catalog_id):
                    record = value
            except (OSError, ValueError, KeyError, TypeError):
                pass
        cells = {}
        for rid in ids:
            scope, key = rid.split("|", 1)
            cells[rid] = (_cell(record, key.removeprefix("total_"), scope) if record is not None
                          else _blank("Для этой версии дня расчёт ВНТ ещё не готов."))
        return cells
