"""Manual buyer-search measurements. This store is owned exclusively by Bidder."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from packages.application.sku_catalog import unified_readers
from packages.adapters.bidder_catalog import CLEAN, LEGACY_CARD, daily
from packages.adapters.bidder_weights import load_weights
from packages.contracts.wb_regional_supply import DISTRICT_LABELS_RU, DISTRICT_SHORT_LABELS_RU


PICKUPS_FILE = Path(__file__).resolve().parents[1] / "domain" / "bidder_pickups.json"
DEPTH = 100
LIVE_SECONDS = 100


class BidderError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def pickups():
    points = json.loads(PICKUPS_FILE.read_text(encoding="utf-8"))
    for point in points:
        region = point["wb_region"]
        point["region_name"] = DISTRICT_LABELS_RU[region].removesuffix(" федеральный округ")
        point["region_short"] = DISTRICT_SHORT_LABELS_RU[region]
    return points


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def last_closed_day():
    return datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)


class MonitorStore:
    def __init__(self, root):
        self.root = Path(root)
        self.db = self.root / "bidder.sqlite3"

    def initialize(self):
        self.root.mkdir(mode=0o750, parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o660)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS worker(singleton INTEGER PRIMARY KEY, seen REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS runs(
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL, day TEXT NOT NULL,
                    settings TEXT NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
                    done INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
                    result TEXT, finished REAL
                );
                CREATE TABLE IF NOT EXISTS bidder_readings(
                    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    point_key TEXT NOT NULL, phrase TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(run_id,point_key,phrase)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_bidder_run ON runs((1))
                    WHERE state IN ('queued', 'running');
            """)

    @contextmanager
    def connection(self, *, write=False):
        mode = "rw" if write else "ro"
        try:
            db = sqlite3.connect(f"{self.db.resolve().as_uri()}?mode={mode}", uri=True, timeout=1)
        except sqlite3.OperationalError as exc:
            raise BidderError("Хранилище Bidder пока недоступно", 503) from exc
        try:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
            with db:
                yield db
        finally:
            db.close()

    def beat(self, *, recover=False):
        with self.connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO worker VALUES(1,?)", (time.time(),))
            if recover:
                db.execute("""UPDATE runs SET state='interrupted', finished=?, message=?
                              WHERE state='running'""", (time.time(), "Исполнитель перезапущен. Сохранены подтверждённые результаты."))

    @staticmethod
    def online(db):
        row = db.execute("SELECT seen FROM worker WHERE singleton=1").fetchone()
        return bool(row and time.time() - row[0] <= LIVE_SECONDS)

    def catalog(self, day):
        try:
            return daily(self.root, day)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise BidderError("Не удалось прочитать справочник Bidder", 503) from exc

    def sku_options(self):
        day = last_closed_day()
        catalog = self.catalog(day)
        if unified_readers() and not (catalog or {}).get("catalog_version"):
            return {"skus": [], "catalog_version": None, "note": "Версия справочника за выбранный день ещё не подтверждена"}
        if catalog is None:
            legacy = load_weights(self.root, day)[0]
            available = any(legacy.get("clusters", {}).values())
            return {"skus": [dict(LEGACY_CARD, available=available,
                                  reason="" if available else "Веса за период ещё недоступны")],
                    "note": "Полный справочник за вчера ещё не подготовлен"}
        options = []
        reasons = {"no_search_cpm": "Нет поисковой CPM", "search_cpm_unconfirmed": "Поисковая CPM не подтверждена"}
        for row in catalog["rows"]:
            available = any(row.get("clusters", {}).values())
            code = (row.get("error") or {}).get("code")
            if available:
                reason = ""
            elif code:
                reason = reasons.get(code, "Статистика ключей за период не подтверждена")
            else:
                reason = "Нет показов по доступным ключам за период"
            options.append(dict(nm=row["nm"], name=row["name"], category=row["category"],
                                available=available, reason=reason))
        return {"skus": options, "note": "", "catalog_version": catalog.get("catalog_version")}

    def submit(self, run_id, owner, selected, coverage, skus=(CLEAN,), catalog_version=None):
        if skus == (CLEAN,):
            skus = [CLEAN]
        if (not isinstance(skus, list) or not skus or any(type(nm) is not int or nm <= 0 for nm in skus)
                or len(set(skus)) != len(skus)):
            raise BidderError("Выберите одну или несколько карточек из списка")
        if (not isinstance(selected, list) or not selected
                or not all(isinstance(key, str) for key in selected)
                or len(set(selected)) != len(selected)):
            raise BidderError("Выберите один или несколько ПВЗ из списка")
        if type(coverage) is not int or not 1 <= coverage <= 100:
            raise BidderError("Охват должен быть целым числом от 1 до 100")
        with self.connection(write=True) as db:
            before = db.execute("SELECT owner, settings FROM runs WHERE id=?", (run_id,)).fetchone()
            if before:
                saved = json.loads(before["settings"])
                if (before["owner"] != owner or saved["coverage"] != coverage
                        or saved.get("catalog_version") != catalog_version
                        or set(saved.get("skus", [CLEAN])) != set(skus)
                        or {p["key"] for p in saved["pickups"]} != set(selected)):
                    raise BidderError("Этот номер запуска уже использован с другими параметрами", 409)
                return run_id
            wanted = set(selected)
            points = [p for p in pickups() if p["key"] in wanted]
            if len(points) != len(wanted):
                raise BidderError("Выберите ПВЗ из действующего списка регионов WB")
            day = last_closed_day()
            snapshot = self.catalog(day)
            wanted_skus = set(skus)
            prepared = None
            if unified_readers() or catalog_version is not None:
                if not catalog_version or not snapshot or snapshot.get("catalog_version") != catalog_version:
                    raise BidderError("Справочник изменился. Обновите список карточек", 409)
            if snapshot is None:
                if wanted_skus != {CLEAN}:
                    raise BidderError("Для этих карточек ещё нет снимка за период")
            else:
                rows = [r for r in snapshot["rows"] if r["nm"] in wanted_skus]
                if len(rows) != len(skus) or not all(any(r.get("clusters", {}).values()) for r in rows):
                    raise BidderError("Для выбранных карточек недоступны веса поиска")
                prepared = encoded(plan(rows, coverage))
            settings = encoded({"pickups": points, "coverage": coverage, "skus": sorted(skus),
                                **({"catalog_version": catalog_version} if catalog_version else {})})
            if not self.online(db):
                raise BidderError("Исполнитель Bidder не подключён", 503)
            if db.execute("SELECT 1 FROM runs WHERE state IN ('queued','running')").fetchone():
                raise BidderError("Замер уже выполняется. Дождитесь его окончания.", 409)
            db.execute("""INSERT INTO runs(id,owner,created,day,settings,state,result) VALUES (?,?,?,?,?,'queued',?)""",
                       (run_id, owner, time.time(), day.isoformat(), settings, prepared))
            db.execute("DELETE FROM runs WHERE id IN (SELECT id FROM runs ORDER BY created DESC LIMIT -1 OFFSET 30)")
        return run_id

    def claim(self):
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE runs SET state='running' WHERE id=?", (row["id"],))
                return dict(row) | {"settings": json.loads(row["settings"])}

    def checkpoint(self, run_id, message, done, total, point_key, phrase, value):
        # Each unique search is durable without rewriting every earlier SKU and pickup.
        with self.connection(write=True) as db:
            changed = db.execute("UPDATE runs SET message=?,done=?,total=? WHERE id=? AND state='running'",
                                 (message, done, total, run_id)).rowcount
            if changed:
                db.execute("INSERT OR REPLACE INTO bidder_readings VALUES(?,?,?,?,?)",
                           (run_id, point_key, phrase, value.get("state", "point"), encoded(value)))

    def update(self, run_id, state, message, done, total, result=None):
        finished = None if state == "running" else time.time()
        with self.connection(write=True) as db:
            updated = db.execute("""UPDATE runs SET state=?,message=?,done=?,total=?,result=coalesce(?,result),finished=?
                          WHERE id=? AND state='running'""",
                       (state, message, done, total, encoded(result) if result is not None else None,
                        finished, run_id)).rowcount
            if updated and state != "running" and result is not None:
                db.execute("DELETE FROM bidder_readings WHERE run_id=?", (run_id,))

    def progress(self, run_id):
        with self.connection() as db:
            row = db.execute("SELECT id,state,message,done,total FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise BidderError("Замер не найден", 404)
            online = self.online(db)
            info = dict(row)
            if info["state"] in ("queued", "running"):
                counts = dict(db.execute("""SELECT state,count(*) FROM bidder_readings
                                            WHERE run_id=? AND phrase<>'' GROUP BY state""", (run_id,)))
                info.update(measured=counts.get("ok", 0), partial=counts.get("partial", 0),
                            errors=counts.get("error", 0), skipped=info["done"] - sum(counts.values()))
                if not online:
                    info["message"] = "Нет связи с исполнителем. Сохранённые результаты доступны."
            return {"online": online, "run": info}

    def status(self, run_id=None):
        with self.connection() as db:
            online = self.online(db)
            if run_id:
                row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
                if not row:
                    raise BidderError("Замер не найден", 404)
            else:
                row = db.execute("SELECT * FROM runs ORDER BY created DESC LIMIT 1").fetchone()
            run = None
            if row:
                run = {key: row[key] for key in ("id","state","created","finished","day","message","done","total")}
                run["settings"] = json.loads(row["settings"])
                run["result"] = json.loads(row["result"]) if row["result"] else None
                if run["result"] and run["result"].get("incremental"):
                    readings = db.execute("SELECT point_key,phrase,payload FROM bidder_readings WHERE run_id=?", (run["id"],))
                    changed = set()
                    for key, phrase, payload in readings:
                        point = run["result"]["points"].setdefault(key, {"observations": {}, "summary": {}, "error": None})
                        if phrase:
                            point["observations"][phrase] = json.loads(payload)
                        else:
                            point["error"] = json.loads(payload).get("error")
                        changed.add(key)
                    for key in changed:
                        unit = run["result"]["points"][key]
                        unit["summary"] = {str(c["nm"]): summarize(c, unit["observations"]) for c in run["result"]["cards"]}
                if run["result"]:
                    for point in run["result"].get("points", {}).values():
                        for card in run["result"]["cards"]:
                            old = point.get("summary", {}).get(str(card["nm"]))
                            if old is not None and "weighted_sum" not in old:
                                old.update(summarize(card, point.get("observations", {})))
                observations = [observation for point in (run["result"] or {}).get("points", {}).values()
                                for observation in point.get("observations", {}).values()]
                run["measured"] = sum(obs["state"] == "ok" for obs in observations)
                run["partial"] = sum(obs["state"] == "partial" for obs in observations)
                run["errors"] = len(observations) - run["measured"] - run["partial"]
                finished_slots = run["done"] if run["state"] in ("queued", "running") else run["total"]
                run["skipped"] = finished_slots - len(observations)
                if not online and run["state"] in ("running", "queued"):
                    run["message"] = "Нет связи с исполнителем. Сохранённые результаты доступны."
            return {"online": online, "run": run}


def plan(rows, coverage):
    cards = []
    for row in rows:
        card = {k: row[k] for k in ("name", "nm", "total")}
        card["category"] = row.get("category", "Clean" if row["nm"] == CLEAN else "Другое")
        card["campaigns"] = row.get("campaigns") or ([row["campaign"]] if row.get("campaign") else [])
        if len(card["campaigns"]) == 1:
            card["campaign"] = card["campaigns"][0]
        card["warning"] = row.get("warning")
        card["basis"] = row.get("total_basis", "")
        card["error"] = row.get("error")
        card["clusters"] = []
        card["selected_views"] = 0
        if not card["error"] and (row["total"] or row.get("warning")):
            for phrase, weight in sorted(row["clusters"].items(), key=lambda item: (-item[1], item[0])):
                chosen = weight > 0 and (row["total"] is None or card["selected_views"] * 100 < row["total"] * coverage)
                card["clusters"].append({"phrase": phrase, "weight": weight, "selected": chosen})
                if chosen:
                    card["selected_views"] += weight
        cards.append(card)
    return {"cards": cards, "points": {}, "depth": DEPTH,
            "weights_sha256": hashlib.sha256(encoded(rows).encode()).hexdigest()}


def summarize(card, observations):
    weighted = found = scanned = 0
    places = []
    for cluster in card["clusters"]:
        if not cluster["selected"]:
            continue
        reading = observations.get(cluster["phrase"], {})
        if reading.get("state") not in ("ok", "partial") or str(card["nm"]) in reading.get("unverified", []):
            continue
        scanned += cluster["weight"]
        rank = reading["ranks"].get(str(card["nm"]))
        if rank is not None:
            weighted += rank * cluster["weight"]
            found += cluster["weight"]
            places.append(rank)
    return {"mean": round(weighted / found, 2) if found else None,
            "weighted_sum": weighted, "found": len(places), "range": [min(places), max(places)] if places else None,
            "found_weight": found, "scanned_weight": scanned}
