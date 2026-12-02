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
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("PRAGMA query_only=ON")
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

    def submit(self, run_id, owner, selected, coverage):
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
                        or {p["key"] for p in saved["pickups"]} != set(selected)):
                    raise BidderError("Этот номер запуска уже использован с другими параметрами", 409)
                return run_id
            wanted = set(selected)
            points = [p for p in pickups() if p["key"] in wanted]
            if len(points) != len(wanted):
                raise BidderError("Выберите ПВЗ из действующего списка регионов WB")
            settings = encoded({"pickups": points, "coverage": coverage})
            if not self.online(db):
                raise BidderError("Исполнитель Bidder не подключён", 503)
            if db.execute("SELECT 1 FROM runs WHERE state IN ('queued','running')").fetchone():
                raise BidderError("Замер уже выполняется. Дождитесь его окончания.", 409)
            db.execute("""INSERT INTO runs(id,owner,created,day,settings,state) VALUES (?,?,?,?,?,'queued')""",
                       (run_id, owner, time.time(), last_closed_day().isoformat(), settings))
            db.execute("DELETE FROM runs WHERE id IN (SELECT id FROM runs ORDER BY created DESC LIMIT -1 OFFSET 30)")
        return run_id

    def claim(self):
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE runs SET state='running' WHERE id=?", (row["id"],))
                return dict(row) | {"settings": json.loads(row["settings"])}

    def update(self, run_id, state, message, done, total, result=None):
        finished = None if state == "running" else time.time()
        with self.connection(write=True) as db:
            db.execute("""UPDATE runs SET state=?,message=?,done=?,total=?,result=coalesce(?,result),finished=?
                          WHERE id=? AND state='running'""",
                       (state, message, done, total, encoded(result) if result is not None else None,
                        finished, run_id))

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
                observations = [observation for point in (run["result"] or {}).get("points", {}).values()
                                for observation in point.get("observations", {}).values()]
                run["measured"] = sum(obs["state"] == "ok" for obs in observations)
                run["errors"] = len(observations) - run["measured"]
                finished_slots = run["done"] if run["state"] in ("queued", "running") else run["total"]
                run["skipped"] = finished_slots - len(observations)
                if not online and run["state"] in ("running", "queued"):
                    run["message"] = "Нет связи с исполнителем. Сохранённые результаты доступны."
            return {"online": online, "run": run}


def plan(rows, coverage):
    cards = []
    for row in rows:
        card = {k: row[k] for k in ("name", "nm", "campaign", "total")}
        card["basis"] = row.get("total_basis", "")
        card["error"] = row.get("error")
        card["clusters"] = []
        card["selected_views"] = 0
        if not card["error"] and row["total"]:
            for phrase, weight in sorted(row["clusters"].items(), key=lambda item: (-item[1], item[0])):
                chosen = card["selected_views"] * 100 < row["total"] * coverage and weight > 0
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
        if reading.get("state") != "ok":
            continue
        scanned += cluster["weight"]
        rank = reading["ranks"].get(str(card["nm"]))
        if rank is not None:
            weighted += rank * cluster["weight"]
            found += cluster["weight"]
            places.append(rank)
    return {"mean": round(weighted / found, 2) if found else None,
            "found": len(places), "range": [min(places), max(places)] if places else None,
            "found_weight": found, "scanned_weight": scanned}
