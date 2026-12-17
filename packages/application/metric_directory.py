"""Versioned directory. Day checks consume global assignments only."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import json
import re
import sqlite3
from uuid import uuid4

from packages.application import personal_ui_store as personal
from packages.application.metric_directory_catalog import (
    GROUPS, RETIRED, INVENTORY_FBS_FACILITY_PREFIX, INVENTORY_FBS_TOTAL_KEY, catalog,
)

BUILTIN = {"stock": {"name": "Остаток или заказ", "condition": "stock"}}
EMPTY = {"groups": {}, "assignments": {}, "archived": [], "rules": BUILTIN}
DISPLAY = {"shown", "collapsed", "hidden"}
GLOBAL = "metrics"
FORMAT = 1


class Conflict(ValueError):
    pass


def read(db, section, user=""):
    # Separate table: legacy migration enumerates every key in views as a domain projection.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='directory_preferences'").fetchone():
        row = db.execute("SELECT * FROM directory_preferences WHERE section=? AND principal=?",
                         (section, user)).fetchone()
        if row:
            if row["format"] != FORMAT:
                raise personal.StoreError("unknown directory version")
            return row["revision"], json.loads(row["content"])
    return 0, deepcopy(EMPTY) if section == GLOBAL else {}


def write(db, section, user, revision, content, actor):
    db.execute("""CREATE TABLE IF NOT EXISTS directory_preferences (
        section TEXT NOT NULL, principal TEXT NOT NULL, format INTEGER NOT NULL, revision INTEGER NOT NULL,
        content TEXT NOT NULL, updated_at TEXT NOT NULL, actor TEXT NOT NULL,
        PRIMARY KEY(section,principal))""")
    db.execute("""INSERT INTO directory_preferences VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(section,principal) DO UPDATE SET revision=excluded.revision,content=excluded.content,
            updated_at=excluded.updated_at,actor=excluded.actor""",
        (section, user, FORMAT, revision+1, personal.canonical(content), now(), actor))


def now():
    return datetime.now(timezone.utc).isoformat()


def archived_keys(runtime):
    with personal.session(runtime) as db:
        _, state = read(db, GLOBAL)
        return sorted({k for identity in state["archived"] for k in identity.split("::")[1:]})


def _global_rules(runtime):
    """No activation, migration or creation of a preferences store by a cycle."""
    if not (runtime.runtime_dir / personal.MARKER).exists():
        if (runtime.runtime_dir / personal.WITNESS).exists() or any(runtime.runtime_dir.glob("personal_ui.*.sqlite3")):
            raise personal.StoreError("missing directory marker")
        return EMPTY
    with personal.lifecycle(runtime, False):
        state = personal.marker(runtime)
        if not state or state["phase"] != "active":
            raise personal.StoreError("directory unavailable")
        path = personal.db_path(runtime, state)
        personal.safe_file(path)
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if db.execute("SELECT id,format FROM identity").fetchall() != [(state["id"], personal.FORMAT)]:
                raise personal.StoreError("directory identity changed")
            db.row_factory = sqlite3.Row
            return read(db, GLOBAL)[1]


def day_rules(runtime, *, state, facilities, fbs_source=None):
    """Freeze effective semantics. A display edit, group rename or archive is not a rule change."""
    from packages.application.registry_upload_http_entrypoint import WEB_VITRINA_ACTIVITY_ITEM_COPY
    rows = catalog(runtime, None, state=state, facilities=facilities)
    try:
        common = _global_rules(runtime)
    except (OSError, sqlite3.Error, personal.StoreError, ValueError, KeyError):
        common = None
    policies = {}
    labels = {k: source["label_ru"] for k, source in WEB_VITRINA_ACTIVITY_ITEM_COPY.items()}
    labels.update(catalog="Ассортимент", activity="Активность товара")
    for row in rows:
        identity = row["id"]
        rule = dict(row["policy"], group=row["group"])
        assigned = common["assignments"].get(identity) if common is not None else None
        condition = common["rules"].get(assigned, {}).get("condition") if assigned else ""
        if common is None or condition not in ("", "stock") or (condition and not row["compatible"]):
            condition = "unknown"
        rule["condition"] = condition or "auto"
        if fbs_source and rule["group"] == "stock":
            # Older snapshots bundled both warehouses with WB. Keep the actual
            # dependency set in the rule version and in every published cell.
            key = row["sku"]
            if key == INVENTORY_FBS_TOTAL_KEY or key.startswith(INVENTORY_FBS_FACILITY_PREFIX):
                for level in rule["levels"].values():
                    level["sources"] = [fbs_source]
            elif key == "stock_total":
                for level in rule["levels"].values():
                    level["sources"] = ["stocks", fbs_source]
        policies[identity] = rule
        for level in rule["levels"].values():
            labels[level["key"]] = row["name"]
    return dict(version=personal.digest(policies), policies=policies, labels=labels)


def _display(config, row):
    if config.get("version", 0) >= 4:
        display = config.get("presentation", {}).get("display", {})
        value = display.get(row["id"])
        if value is None and row["total"] == "weighted_price_seller_discounted":
            value = next((display[k] for k in ("total::weighted_price_seller_discounted",
                                               "pair::avg_price_seller_discounted::price_seller_discounted",
                                               "total::avg_price_seller_discounted", "sku::price_seller_discounted")
                          if k in display), None)
        if value is None and row["total"] and row["sku"]:
            value = display.get("total::" + row["total"], display.get("sku::" + row["sku"]))
    else:
        scopes = config.get("scopes", {})
        value = scopes.get("total" if row["total"] else "sku", {}).get("display", {}).get(row["total"] or row["sku"])
        if value is None and row["total"] == "weighted_price_seller_discounted":
            value = scopes.get("total", {}).get("display", {}).get("avg_price_seller_discounted")
            if value is None:
                value = scopes.get("sku", {}).get("display", {}).get(row["sku"])
    return value if value in DISPLAY else row["default"]


def _set_display(config, row, value):
    if config.setdefault("version", 5) >= 4:
        presentation = config.setdefault("presentation", {})
        display = presentation.setdefault("display", {})
        display[row["id"]] = value
        if row["total"] and row["sku"]:
            # Keep an earlier partial-page identity in sync until the next native save.
            for alias in ("total::" + row["total"], "sku::" + row["sku"]):
                if alias in display:
                    display[alias] = value
        presentation["manual"] = True
    else:
        scope = config.setdefault("scopes", {}).setdefault("total" if row["total"] else "sku", {})
        scope.setdefault("display", {})[row["total"] or row["sku"]] = value
        scope["manual"] = True
    if row["sku"].startswith("inventory_"):
        known = config.setdefault("migrations", {}).setdefault("inventory_planning_metric_keys_v1", [])
        if row["sku"] not in known:
            known.append(row["sku"])


def _snapshot(rows, common, config, version, revision, admin):
    items = []
    for row in rows:
        identity = row["id"]
        items.append(dict(row, group=common["groups"].get(identity, row["group"]),
                          display=_display(config, row), rule=common["assignments"].get(identity, ""),
                          archived=identity in common["archived"]))
    groups = dict(GROUPS)
    if any(row["group"] == "other" for row in items):
        groups["other"] = "Прочие"
    return dict(rows=items, rules=common["rules"], groups=groups, admin=admin,
                token=personal.digest([version, revision, rows]), revision=revision, version=version)


def _archive_check(runtime, db, rows):
    # Archiving masks only the table and pickers, after all report/metric evaluation.
    # Inspect both live formula dependencies and legacy presets, without rewriting either.
    keys = {k for r in rows for k in (r["total"], r["sku"]) if k}
    if keys & RETIRED or any(not r["archivable"] or not r["source"] for r in rows):
        raise ValueError("Источник или связь с отчётом не подтверждены. Архивирование недоступно.")
    snapshot = runtime.load_current_state(read_only=True)
    refs = {f.formula_id: set(re.findall(r"\{([^}]+)\}", f.expression)) for f in snapshot.formulas_v2}
    dependents = [m.metric_key for m in snapshot.metrics_v2 if m.enabled and m.metric_key not in keys
                  and keys & (refs.get(m.calc_ref, set()) | set(m.calc_ref.split("/")))]
    presets = 0
    for record in db.execute("SELECT payload_json FROM views WHERE config_key=? AND anchor=0", (personal.METRICS,)):
        profile = json.loads(record[0])
        for preset in profile.get("sku_presets", []):
            if keys.intersection(preset.get("metric_keys", [])):
                presets += 1
    return (f"Связанных расчётов в реестре — {len(dependents)}, сохранённых наборов — {presets}. "
            "Источники, отчёты, расчёты и личные настройки сохранятся.")


def _rule_edit(common, payload, by_id):
    action, key = payload["action"], payload.get("key", "")
    rules = common["rules"]
    if action != "create" and key not in rules:
        raise ValueError("Правило не найдено.")
    linked = [rid for rid, value in common["assignments"].items() if value == key]
    if action == "delete":
        if key in BUILTIN or linked:
            raise ValueError("Удалить можно только свободное пользовательское правило.")
        del rules[key]
        return 1, []
    name = payload.get("name", "")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 70 or not name.isprintable():
        raise ValueError("Введите название длиной до 70 знаков.")
    name = name.strip()
    if action == "edit" and key in BUILTIN:
        raise ValueError("Встроенное условие можно скопировать.")
    if name.casefold() == "авто" or any(rule["name"].casefold() == name.casefold()
                                         for k, rule in rules.items() if action != "edit" or k != key):
        raise ValueError("Это название уже занято.")
    condition = rules[key]["condition"] if action == "copy" else payload.get("condition", "")
    if condition not in ("", "stock"):
        raise ValueError("Условие не поддерживается.")
    if action != "edit":
        key = uuid4().hex
        linked = []
    if any(rid not in by_id or (condition and not by_id[rid]["compatible"]) for rid in linked):
        raise ValueError("Проверьте совместимость привязанных метрик.")
    definition = dict(name=name, condition=condition)
    changed = rules.get(key) != definition
    rules[key] = definition
    return int(changed), [by_id[rid]["name"] for rid in linked]


def _change(runtime, db, snapshot, common, config, payload):
    action = payload.get("action")
    fields = {"action", "token", "confirm"}
    rule_actions = {"create": {"name", "condition"}, "edit": {"key", "name", "condition"},
                    "copy": {"key", "name"}, "delete": {"key"}}
    if not isinstance(action, str) or action not in {*rule_actions, "archive", "restore", "group", "rule", "display"}:
        raise ValueError("Неизвестное действие.")
    if action != "display" and not snapshot["admin"]:
        raise PermissionError
    by_id = {row["id"]: row for row in snapshot["rows"]}
    if action in rule_actions:
        if set(payload) - fields - rule_actions[action] or not isinstance(payload.get("key", ""), str):
            raise ValueError("Недопустимые параметры проекта.")
        changed, affected = _rule_edit(common, payload, by_id)
        return dict(selected=1, changed=changed, affected=affected)
    ids = payload.get("ids")
    if (set(payload) - fields - {"ids", "value"} or not isinstance(ids, list) or not ids
            or len(ids) > len(by_id) or any(not isinstance(k, str) or k not in by_id for k in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("Проверьте состав выделения.")
    rows = [by_id[k] for k in ids]
    value = payload.get("value", "")
    if not isinstance(value, str) or any(row["archived"] != (action == "restore") for row in rows):
        raise ValueError("Состояние строк не соответствует действию.")
    if action == "display" and value not in DISPLAY or action == "group" and value not in GROUPS:
        raise ValueError("Неизвестное значение.")
    if action == "rule" and value:
        rule = common["rules"].get(value)
        if rule is None or (rule["condition"] and not all(r["compatible"] for r in rows)):
            raise ValueError("Условие подходит только для товарных метрик поиска и воронки.")
    effect = ""
    if action in {"archive", "restore"}:
        effect = _archive_check(runtime, db, rows)
        if action == "archive":
            common["archived"].extend(ids)
        else:
            common["archived"] = sorted(set(common["archived"]) - set(ids))
    changed = 0
    for row in rows:
        if row.get(action) == value:
            continue
        if action == "display":
            _set_display(config, row, value)
        elif action == "group":
            common["groups"][row["id"]] = value
        elif action == "rule":
            if value:
                common["assignments"][row["id"]] = value
            else:
                common["assignments"].pop(row["id"], None)
        changed += 1
    return dict(selected=len(ids), changed=changed, effect=effect)


def directory(runtime, user, admin, history_root=None, payload=None):
    """Preview and apply share the same operation. Each batch has exactly one writer."""
    from packages.application.registry_upload_http_entrypoint import WEB_VITRINA_USER_CONFIG_SCHEMA_VERSION
    with personal.session(runtime) as db, db:
        db.execute("BEGIN IMMEDIATE" if payload is not None else "BEGIN")
        rows = catalog(runtime, history_root)
        version, common = read(db, GLOBAL)
        view = personal._metric(db, user)
        revision, config = view["revision"], view["config"] or {}
        snapshot = _snapshot(rows, common, config, version, revision, admin)
        if payload is None:
            return snapshot
        if not isinstance(payload, dict) or payload.get("token") != snapshot["token"]:
            raise Conflict("Справочник или личный вид изменился. Обновите список и проверьте выбор.")
        changes = _change(runtime, db, snapshot, common, config, payload)
        confirmation = personal.digest([user, payload["token"], {k:v for k,v in payload.items() if k != "confirm"}, changes])
        if "confirm" not in payload:
            return dict(changes, confirm=confirmation)
        if payload["confirm"] != confirmation or catalog(runtime, history_root) != rows:
            raise Conflict("Состав или последствия изменились. Обновите список.")
        if changes["changed"]:
            if payload["action"] == "display":
                saved = personal.save_metric_view(db, user, WEB_VITRINA_USER_CONFIG_SCHEMA_VERSION,
                                                  config, now(), revision)
                revision = saved["revision"]
            else:
                write(db, GLOBAL, "", version, common, user)
                version += 1
        return _snapshot(rows, common, config, version, revision, admin)


def notifications(runtime, user, channels, payload=None):
    with personal.session(runtime) as db, db:
        db.execute("BEGIN IMMEDIATE" if payload is not None else "BEGIN")
        revision, values = read(db, "notifications", user)
        if payload is not None:
            if (not isinstance(payload, dict) or set(payload) != {"revision", "channel", "enabled"}
                    or not isinstance(payload["channel"], str) or type(payload["enabled"]) is not bool
                    or type(payload["revision"]) is not int):
                raise ValueError("Некорректная настройка.")
            if payload["revision"] != revision:
                raise Conflict("Настройки изменились. Обновите список.")
            key = payload["channel"]
            if not channels.get(key):
                raise PermissionError
            if values.get(key) != payload["enabled"]:
                values[key] = payload["enabled"]
                write(db, "notifications", user, revision, values, user)
                revision += 1
        return dict(revision=revision, channels=channels, values={k:v for k,v in values.items() if k in channels})
