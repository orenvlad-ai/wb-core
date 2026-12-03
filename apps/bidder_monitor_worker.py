"""Dedicated manual monitor. Start separately from WebCore and the business-data cycle."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import date
import fcntl
import json
import os
import sqlite3
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.adapters.bidder_browser import ObservationError, PickupUnavailable, StorefrontUnavailable, point_session
from packages.adapters.bidder_weights import load_weights
from packages.application.bidder_monitor import BidderError, MonitorStore, plan, summarize


@contextmanager
def exclusive(root):
    root.mkdir(mode=0o750, parents=True, exist_ok=True)
    with (root / "worker.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Исполнитель Bidder уже занимает этот каталог")
        yield


def perform(store, job, *, weights=load_weights, session=point_session, budget=None):
    options = job["settings"]
    if job.get("result"):
        result = json.loads(job["result"])
    else:
        rows = weights(store.root, date.fromisoformat(job["day"]))
        result = plan(rows, options["coverage"])
    phrases = {}
    for card in result["cards"]:
        for cluster in card["clusters"]:
            if cluster["selected"]:
                phrases.setdefault(cluster["phrase"], []).append(card["nm"])
    points = options["pickups"]
    total = len(phrases) * len(points)
    done = 0
    allowance = max(3600, len(points) * 120 + total * 15) if budget is None else budget
    deadline = time.monotonic() + allowance
    def save(state, message):
        store.update(job["id"], state, message, done, total, result)
    result["incremental"] = True
    # Persist the frozen plan once; checkpoints store only the new observation.
    save("running", "Готовим замер")
    if not total:
        save("failed", "Нет подходящих данных о показах за выбранные 14 дней")
        return
    errors = any(card["error"] or not card["selected_views"] for card in result["cards"])
    storefront_error = None
    for point in points:
        unit = {"observations": {}, "summary": {}, "error": None}
        result["points"][point["key"]] = unit
        seen = 0
        label = point["city"] + " · " + point["short"]
        store.checkpoint(job["id"], "Проверяем ПВЗ · " + label, done, total, point["key"], "", {"error": None})
        try:
            if storefront_error:
                raise ObservationError("Замер этого ПВЗ пропущен после ограничения доступа со стороны WB")
            if time.monotonic() >= deadline:
                raise ObservationError("Истекло время запуска")
            with session(point) as read:
                failures = 0
                for phrase, skus in phrases.items():
                    if time.monotonic() >= deadline:
                        raise ObservationError("Истекло время запуска")
                    try:
                        unit["observations"][phrase] = read(phrase, skus)
                        if unit["observations"][phrase]["state"] == "partial":
                            errors = True
                        failures = 0
                    except (PickupUnavailable, StorefrontUnavailable):
                        raise
                    except ObservationError as exc:
                        unit["observations"][phrase] = {"state": "error", "error": str(exc)}
                        errors = True
                        failures += 1
                    seen += 1
                    done += 1
                    store.checkpoint(job["id"], label, done, total, point["key"], phrase, unit["observations"][phrase])
                    if failures >= 3:
                        raise ObservationError("Три выдачи подряд не удалось подтвердить")
        except ObservationError as exc:
            if isinstance(exc, StorefrontUnavailable):
                storefront_error = str(exc)
            errors = True
            unit["error"] = str(exc)
        done += len(phrases) - seen
        unit["summary"] = {str(card["nm"]): summarize(card, unit["observations"]) for card in result["cards"]}
        store.checkpoint(job["id"], label, done, total, point["key"], "", {"error": unit["error"]})
    valid = any(obs.get("state") in ("ok", "partial") for unit in result["points"].values() for obs in unit["observations"].values())
    if not valid:
        save("failed", storefront_error or "Не получено ни одной подтверждённой выдачи")
    elif errors:
        save("partial", "Замер завершён частично")
    else:
        save("complete", "Замер завершён")


def serve(root):
    from threading import Event, Thread
    store = MonitorStore(root)
    store.initialize()
    store.beat(recover=True)
    stop = Event()
    def signal():
        last_success = time.monotonic()
        while not stop.wait(5):
            try:
                store.beat()
                last_success = time.monotonic()
            except (sqlite3.Error, OSError, BidderError):
                if time.monotonic() - last_success >= 60:
                    # The OS drops the exclusive lock; the supervisor restarts this
                    # process and marks the interrupted run from its last checkpoint.
                    os._exit(75)
    thread = Thread(target=signal, daemon=True)
    thread.start()
    try:
        while True:
            job = store.claim()
            if not job:
                time.sleep(1)
                continue
            try:
                perform(store, job)
            except Exception:
                # Never expose provider payloads, user sessions or environment variables in the UI.
                run = store.status(job["id"])["run"]
                store.update(job["id"], "failed", "Исполнитель не смог закончить замер",
                             run["done"], run["total"])
    finally:
        stop.set()
        thread.join(timeout=6)
        with store.connection(write=True) as db:
            db.execute("DELETE FROM worker")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    with exclusive(args.root):
        os.nice(10)
        serve(args.root)

if __name__ == "__main__":
    main()
