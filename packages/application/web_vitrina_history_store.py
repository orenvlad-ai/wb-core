"""Unwired history candidate: immutable dated SQLite objects + atomic editions.

Reads evaluate no business formulas, create no files, and open one day at a
time. Writers publish only after a complete producer proof is revalidated.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable
import fcntl
import json
import os
import re
import sqlite3
import time
import uuid
import zlib
from copy import deepcopy
from datetime import date, timedelta

from packages import procedure_journal as journal_log
from packages.application.web_vitrina_history_compiler import CONTRACT, digest, dates_between


class HistoryUnavailable(ValueError):
    pass


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()


def _read(path: Path):
    return json.loads(path.read_bytes())


def _atomic(path: Path, value) -> None:
    temp = path.with_name(path.name + ".writing-" + uuid.uuid4().hex)
    try:
        with temp.open("xb") as file:
            os.chmod(temp, 0o600)
            file.write(_json(value))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
        with _directory_fd(path.parent) as fd:
            os.fsync(fd)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _directory_fd(path: Path):
    fd = os.open(path, os.O_RDONLY)
    try:
        yield fd
    finally:
        os.close(fd)


_UNSET = object()
_HASH = re.compile(r"^[0-9a-f]{64}$")


def source_repair_pins(root: Path) -> dict:
    """Explicit operator repair bases have no implicit four-hour expiration.

    Removal requires a separate reviewed recovery-retention decision. Corrupt
    pins stop collection rather than silently discarding rollback evidence.
    """
    path = root / "SOURCE_REPAIR_PINS.json"
    if not path.exists():
        return {}
    if path.is_symlink() or path.stat().st_size > 256 * 1024:
        raise HistoryUnavailable("source_history_pins_invalid")
    value = _read(path)
    operations = value.get("operations") if isinstance(value, dict) else None
    if (not isinstance(value, dict) or set(value) != {"contract", "operations"} or value["contract"] != "explicit_source_repair_base_pins_v1"
            or not isinstance(operations, dict) or not 1 <= len(operations) <= 366):
        raise HistoryUnavailable("source_history_pins_invalid")
    for operation, entry in operations.items():
        if (not isinstance(operation, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{7,127}", operation)
                or not isinstance(entry, dict) or set(entry) != {"base_edition_id", "claim_sha256"}
                or any(not isinstance(v, str) or not _HASH.fullmatch(v) for v in entry.values())
                or not (root / "editions" / (entry["base_edition_id"] + ".json")).is_file()):
            raise HistoryUnavailable("source_history_pins_invalid")
        if digest(_read(root / "editions" / (entry["base_edition_id"] + ".json"))) != entry["base_edition_id"]:
            raise HistoryUnavailable("source_history_pins_invalid")
    return operations


def validate_vector(vector: dict) -> None:
    # No automatic adapter may claim no-change with incomplete coverage.
    if vector.get("coverage") not in {"complete_frozen_native_v1", "complete_live_native_v1"}:
        raise HistoryUnavailable("source_dependency_coverage_unknown")
    if not vector.get("epoch") or not isinstance(vector.get("dates"), dict) or not vector["dates"]:
        raise HistoryUnavailable("invalid_dependency_vector")
    for day, token in vector["dates"].items():
        dates_between(day, day)
        if not isinstance(token, str) or not _HASH.fullmatch(token):
            raise HistoryUnavailable("invalid_dated_dependency")


class HistoryStore:
    def __init__(self, root: Path, *, max_days: int = 366, max_rows: int = 512,
                 max_reply_bytes: int = 8 * 1024 * 1024,
                 max_store_bytes: int = 2 * 1024**3, read_cache=None):
        self.root = Path(root)
        self.max_days, self.max_rows = max_days, max_rows
        self.max_reply_bytes, self.max_store_bytes = max_reply_bytes, max_store_bytes
        self._read_cache = read_cache
        self.daily_sales_writer = None

    @contextmanager
    def _writer(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in ("objects", "catalogs", "editions"):
            (self.root / name).mkdir(mode=0o700, exist_ok=True)
        with (self.root / "writer.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise HistoryUnavailable("history_builder_busy") from None
            try:
                # Only our private object-writing pattern; never served objects.
                for path in (self.root / "objects").glob(".building-*"):
                    if path.is_file():
                        path.unlink()
                yield lock.fileno()
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _current(self):
        pointer = self.root / "CURRENT.json"
        return _read(pointer) if pointer.exists() else None

    def edition(self, edition_id: str | None = None) -> dict:
        pointer = self._current()
        if not pointer:
            raise HistoryUnavailable("history_not_ready")
        edition_id = edition_id or pointer["current"]
        if len(edition_id) != 64 or any(c not in "0123456789abcdef" for c in edition_id):
            raise HistoryUnavailable("snapshot_expired")
        path = self.root / "editions" / (edition_id + ".json")
        if not path.is_file():
            raise HistoryUnavailable("snapshot_expired")
        edition = _read(path)
        if digest(edition) != edition_id:
            raise HistoryUnavailable("history_edition_corrupt")
        return edition

    def _write_checked_day(self, unit, catalog_id, deadline):
        if "fulfillment" not in unit:
            return self._write_day(unit)
        from packages.application.fulfillment_history import verify
        verify(unit)
        expected = digest(unit)
        ref = self._write_day(unit)
        if ref != expected:
            raise ValueError("fulfillment_history_object_mismatch")
        self._check_checkpoint(unit["date"], ref, catalog_id, deadline)
        return ref

    def _check_checkpoint(self, day, ref, catalog_id, deadline):
        from packages.application.owned_history_native_ack import _object
        _object(self, day, ref, catalog_id, deadline or float("inf"))

    def _write_day(self, unit: dict) -> str:
        if unit.get("contract") != CONTRACT or not unit.get("cells"):
            raise ValueError("invalid compiler day")
        if any(len(cell) != 16 or len(_json(cell)) > 65536 for cell in unit["cells"].values()):
            raise ValueError("invalid compiler cell")
        if sum(len(_json(cell)) for cell in unit["cells"].values()) > 64 * 1024**2:
            raise ValueError("history day limit exceeded")
        object_id = digest(unit)
        target = self.root / "objects" / (object_id + ".sqlite3")
        if target.exists():
            return object_id
        temp = self.root / "objects" / (".building-" + uuid.uuid4().hex)
        try:
            with closing(sqlite3.connect(temp)) as conn:
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("CREATE TABLE cells(row_id TEXT PRIMARY KEY, payload BLOB NOT NULL) WITHOUT ROWID")
                conn.execute("CREATE TABLE metadata(payload TEXT NOT NULL)")
                conn.execute("INSERT INTO metadata VALUES(?)", (_json(
                    {k: v for k, v in unit.items() if k != "cells"}).decode(),))
                conn.executemany("INSERT INTO cells VALUES(?,?)", (
                    (row_id, zlib.compress(_json(cell), 6)) for row_id, cell in unit["cells"].items()))
                conn.commit()
            if self._usage() > self.max_store_bytes:
                raise HistoryUnavailable("history_storage_limit")
            os.chmod(temp, 0o600)
            with temp.open("rb") as file:
                os.fsync(file.fileno())
            os.replace(temp, target)
            with _directory_fd(target.parent) as fd:
                os.fsync(fd)
            return object_id
        finally:
            for suffix in ("", "-journal", "-wal", "-shm"):
                Path(str(temp) + suffix).unlink(missing_ok=True)

    def update(self, *, vector: dict, catalog: dict, compile_day: Callable[[str], dict],
               revalidate: Callable[[], dict], max_recomputes: int = 366,
               deadline_monotonic: float | None = None, expected_base=_UNSET,
               business_date: str | None = None, backfill_dates: list[str] | None = None,
               metric_start_dates: dict[str, str] | None = None) -> dict:
        if business_date is not None:
            return self._update_rolling(vector=vector, catalog=catalog, compile_day=compile_day,
                revalidate=revalidate, max_recomputes=max_recomputes,
                deadline_monotonic=deadline_monotonic, expected_base=expected_base,
                business_date=business_date, backfill_dates=backfill_dates or [],
                metric_start_dates=metric_start_dates or {})
        validate_vector(vector)
        if len(vector["dates"]) > self.max_days:
            raise ValueError("history date limit exceeded")
        if len(catalog["rows"]) > 50000 or len(_json(catalog)) > 64 * 1024**2:
            raise ValueError("history catalog limit exceeded")
        if set(catalog["order"]) != set(catalog["rows"]) or len(catalog["order"]) != len(catalog["rows"]):
            raise ValueError("invalid catalog order")
        catalog_id = digest(catalog)
        target_key = digest({"vector": vector, "catalog": catalog_id})
        with self._writer():
            current_pointer = self._current()
            current_id = current_pointer["current"] if current_pointer else None
            if expected_base is not _UNSET and expected_base != current_id:
                return {"status": "superseded", "recomputes": 0}
            current = self.edition() if current_pointer else None
            if current and current["consumed"] == vector and current["catalog"] == catalog_id:
                return {"status": "unchanged", "recomputes": 0,
                    "edition_id": current_pointer["current"]}
            pending_path = self.root / "PENDING.json"
            pending = _read(pending_path) if pending_path.exists() else {}
            if pending.get("target") != target_key or pending.get("base") != current_id:
                refs = {}
                if current and current["consumed"]["epoch"] == vector["epoch"] and current["catalog"] == catalog_id:
                    refs = {day: ref for day, ref in current["days"].items()
                        if vector["dates"].get(day) == current["consumed"]["dates"].get(day)}
                old_vector = pending.get("vector", {})
                if (pending.get("base") == current_id and pending.get("catalog") == catalog_id
                        and old_vector.get("epoch") == vector["epoch"]):
                    refs.update({day: ref for day, ref in pending.get("refs", {}).items()
                        if vector["dates"].get(day) == old_vector.get("dates", {}).get(day)
                        and day in vector["dates"]})
                pending = {"target": target_key, "base": current_pointer["current"] if current_pointer else None,
                    "refs": refs, "vector": vector, "catalog": catalog_id}
                _atomic(pending_path, pending)
            self._collect()
            catalog_path = self.root / "catalogs" / (catalog_id + ".json")
            if not catalog_path.exists():
                self._reserve(len(_json(catalog)))
                _atomic(catalog_path, catalog)
            recomputes = 0
            for day in sorted(vector["dates"]):
                if day in pending["refs"]:
                    if not current or pending["refs"][day] != current["days"].get(day):
                        self._check_checkpoint(day, pending["refs"][day], catalog_id, deadline_monotonic)
                    continue
                if recomputes >= max_recomputes or (
                    deadline_monotonic is not None and time.monotonic() >= deadline_monotonic):
                    return {"status": "pending", "recomputes": recomputes,
                        "completed": len(pending["refs"]), "total": len(vector["dates"])}
                usage = self._usage()
                if usage >= self.max_store_bytes - 16 * 1024**2:
                    raise HistoryUnavailable("history_storage_limit")
                with journal_log.span("history_day", "compile", day=day):
                    unit = compile_day(day)
                if unit["date"] != day or unit["context_epoch"] != catalog["context_epoch"]:
                    raise ValueError("compiler context mismatch")
                if set(unit["cells"]) != set(catalog["rows"]):
                    raise ValueError("compiler row set mismatch")
                pending["refs"][day] = self._write_checked_day(unit, catalog_id, deadline_monotonic)
                recomputes += 1
                _atomic(pending_path, pending)
                journal_log.event("history_day", "checkpoint", "written", day=day)
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return {"status": "pending", "recomputes": recomputes,
                    "completed": len(pending["refs"]), "total": len(vector["dates"])}
            fresh = revalidate()
            validate_vector(fresh)
            if fresh != vector:
                # Pending is retained as unconsumed work, never a published watermark.
                return {"status": "superseded", "recomputes": recomputes}
            edition = {"contract": CONTRACT, "catalog": catalog_id,
                "days": pending["refs"], "consumed": vector}
            edition_id = digest(edition)
            self._reserve(len(_json(edition)) + 4096)
            _atomic(self.root / "editions" / (edition_id + ".json"), edition)
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return {"status": "pending", "recomputes": recomputes,
                    "completed": len(pending["refs"]), "total": len(vector["dates"])}
            _atomic(self.root / "CURRENT.json", {"current": edition_id,
                "previous": current_pointer["current"] if current_pointer else None})
            pending_path.unlink(missing_ok=True)
            self._collect()
            return {"status": "published", "recomputes": recomputes, "edition_id": edition_id}

    @staticmethod
    def day_proofs(edition):
        return edition.get("day_proofs", {day: {"epoch": edition["consumed"]["epoch"],
            "token": token} for day, token in edition["consumed"]["dates"].items()})

    @staticmethod
    def day_catalogs(edition):
        return edition.get("day_catalogs", {day: edition["catalog"] for day in edition["days"]})

    def rolling_scope(self, vector, business_date, backfill_dates=()):
        validate_vector(vector)
        today = date.fromisoformat(business_date)
        first = (today - timedelta(days=13)).isoformat()
        if any(day > business_date for day in vector["dates"]):
            raise HistoryUnavailable("history_future_date_unsupported")
        if not set(backfill_dates) <= set(vector["dates"]):
            raise HistoryUnavailable("history_backfill_outside_source_range")
        return {day for day in vector["dates"] if first <= day <= business_date} | set(backfill_dates)

    def rolling_status(self, vector, business_date, backfill_dates=()):
        scope = self.rolling_scope(vector, business_date, backfill_dates)
        current = self.edition() if self._current() else None
        proofs = self.day_proofs(current) if current else {}
        dirty = {day for day in scope if proofs.get(day) != {
            "epoch": vector["epoch"], "token": vector["dates"][day]}}
        archive = (set(vector["dates"]) | set(proofs)) - scope
        sales = (current or {}).get("rolling14", {}).get("daily_sales")
        return {"dirty_dates": sorted(dirty), "rolling_window_days": 14,
            **({"daily_sales": sales} if sales else {}),
            "window_from": (date.fromisoformat(business_date) - timedelta(days=13)).isoformat(),
            "business_date": business_date,
            "backfill_required": sorted(day for day in archive if day in vector["dates"] and
                (day not in proofs or proofs[day]["token"] != vector["dates"][day])),
            # A new formula/context is not proof that every archived value changed.
            "archive_not_reevaluated": any(day not in vector["dates"] or
                proofs.get(day, {}).get("epoch") != vector["epoch"]
                for day in archive)}

    def start_dates_changed(self, edition, starts):
        if not starts:
            return False
        catalog = _read(self.root / "catalogs" / (edition["catalog"] + ".json"))
        if digest(catalog) != edition["catalog"]:
            raise HistoryUnavailable("history_catalog_corrupt")
        return any(catalog.get("metric_start_dates", {}).get(key) != value
                   for key, value in starts.items())

    def update_rolling_status(self, *, vector, business_date, revalidate,
                              expected_base, deadline_monotonic=None, backfill_dates=()):
        """Publish only a changed archive status; no compiler or day mutation."""
        with self._writer() as writer_fd:
            pointer = self._current()
            current_id = pointer["current"] if pointer else None
            if current_id != expected_base or not pointer:
                return {"status": "superseded", "recomputes": 0}
            old = self.edition()
            status = self.rolling_status(vector, business_date, backfill_dates)
            if status["dirty_dates"]:
                return {"status": "superseded", "recomputes": 0}
            return self._publish_rolling_status(old, current_id, status, vector,
                                                revalidate, deadline_monotonic, writer_fd)

    def _include_daily_sales(self, metadata, refs, catalogs):
        if self.daily_sales_writer is None:
            return
        approval = None
        try:
            result, approval = self.daily_sales_writer(self, refs, catalogs, metadata.get("daily_sales", {}))
        except Exception:
            # Do not publish stale prices as current or reject unrelated metrics.
            # Empty bindings are displayed as a local error and can be replaced.
            result = dict(metadata.get("daily_sales", {}))
            first = (date.fromisoformat(metadata["window_from"]) - timedelta(days=1)).isoformat()
            for day, ref in refs.items():
                if first <= day < metadata["business_date"] or (day in result and result[day]["day"] != ref):
                    result[day] = {"day": ref, "source": "", "ref": ""}
        if result:
            metadata["daily_sales"] = result
        else:
            metadata.pop("daily_sales", None)
        return approval

    def _commit_rolling(self, edition, current_id, deadline_monotonic, approval, writer_fd):
        """One pointer switch. Unconfirmed sales are unreadable even on crash."""
        if approval:
            approval.bind()
        edition_id = digest(edition)
        self._reserve(len(_json(edition)) + 4096)
        _atomic(self.root / "editions" / (edition_id + ".json"), edition)
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return None
        _atomic(self.root / "CURRENT.json", {"current": edition_id, "previous": current_id})
        if approval:
            approval.confirm(writer_fd)
        return edition_id

    def _publish_rolling_status(self, old, current_id, status, vector,
                                revalidate, deadline_monotonic, writer_fd):
        metadata = {key: value for key, value in status.items() if key != "dirty_dates"}
        approval = self._include_daily_sales(metadata, old["days"], self.day_catalogs(old))
        if old.get("rolling14") == metadata and (not approval or approval.current()):
            return {"status": "unchanged", "recomputes": 0, "edition_id": current_id, **status}
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return {"status": "pending", "recomputes": 0, **status}
        if revalidate() != vector:
            return {"status": "superseded", "recomputes": 0}
        edition = {**old, "rolling14": metadata}
        edition_id = self._commit_rolling(edition, current_id, deadline_monotonic, approval, writer_fd)
        if edition_id is None:
            return {"status": "pending", "recomputes": 0, **status}
        self._collect()
        return {"status": "published", "metadata_only": True, "recomputes": 0,
                "edition_id": edition_id, **status}

    def _merged_catalog(self, old_id, fresh, start_dates):
        merged = deepcopy(fresh)
        if old_id:
            old = _read(self.root / "catalogs" / (old_id + ".json"))
            if digest(old) != old_id:
                raise HistoryUnavailable("history_catalog_corrupt")
            if [c["id"] for c in old["columns"]] != [c["id"] for c in fresh["columns"]]:
                raise HistoryUnavailable("history_catalog_columns_incompatible")
            for rid in set(old["rows"]) & set(fresh["rows"]):
                if any(old["rows"][rid].get(key) != fresh["rows"][rid].get(key)
                       for key in ("row_kind", "group_id", "parent_id", "section_id", "depth",
                                   "unit", "semantic_id")) or any(
                       old["rows"][rid].get("values", {}).get(key, [None])[0] !=
                       fresh["rows"][rid].get("values", {}).get(key, [None])[0]
                       for key in ("metric_key", "nm_id")):
                    raise HistoryUnavailable("history_row_identity_incompatible")
            merged["rows"] = {**deepcopy(old["rows"]), **merged["rows"]}
            merged["order"] = old["order"] + [rid for rid in fresh["order"] if rid not in old["rows"]]
            for asset, key in (("renderers", "renderer_id"), ("formatters", "formatter_id")):
                items = {item[key]: item for item in old.get("presentation", {}).get(asset, [])}
                items.update({item[key]: item for item in fresh.get("presentation", {}).get(asset, [])})
                if items or asset in old.get("presentation", {}) or asset in fresh.get("presentation", {}):
                    merged.setdefault("presentation", {})[asset] = list(items.values())
            merged["metric_start_dates"] = {**old.get("metric_start_dates", {}), **start_dates}
        else:
            merged["metric_start_dates"] = dict(start_dates)
        for day in merged["metric_start_dates"].values():
            dates_between(day, day)
        return merged

    def _update_rolling(self, *, vector, catalog, compile_day, revalidate,
                        max_recomputes, deadline_monotonic, expected_base,
                        business_date, backfill_dates, metric_start_dates):
        scope = self.rolling_scope(vector, business_date, backfill_dates)
        if len(vector["dates"]) > self.max_days or len(catalog["rows"]) > 50000:
            raise HistoryUnavailable("history_catalog_limit")
        if set(catalog["order"]) != set(catalog["rows"]) or len(catalog["order"]) != len(catalog["rows"]):
            raise ValueError("invalid catalog order")
        with self._writer() as writer_fd:
            pointer = self._current()
            current_id = pointer["current"] if pointer else None
            if expected_base is not _UNSET and expected_base != current_id:
                return {"status": "superseded", "recomputes": 0}
            old = self.edition() if pointer else None
            status = self.rolling_status(vector, business_date, backfill_dates)
            if old and not status["dirty_dates"] and not self.start_dates_changed(old, metric_start_dates):
                return self._publish_rolling_status(old, current_id, status, vector,
                                                    revalidate, deadline_monotonic, writer_fd)
            fresh_id = digest(catalog)
            merged = self._merged_catalog(old["catalog"] if old else None, catalog, metric_start_dates)
            merged_id = digest(merged)
            if len(_json(merged)) > 64 * 1024**2 or len(merged["rows"]) > 50000:
                raise HistoryUnavailable("history_catalog_limit")
            refs = dict(old["days"]) if old else {}
            proofs = deepcopy(self.day_proofs(old)) if old else {}
            day_catalogs = dict(self.day_catalogs(old)) if old else {}
            pending_path = self.root / "PENDING.json"
            previous = _read(pending_path) if pending_path.exists() else {}
            if previous.get("rolling14") and previous.get("base") == current_id:
                for day in scope:
                    proof = {"epoch": vector["epoch"], "token": vector["dates"][day]}
                    if (previous.get("day_proofs", {}).get(day) == proof and
                            previous.get("day_catalogs", {}).get(day) == fresh_id):
                        if previous["refs"][day] != refs.get(day):
                            self._check_checkpoint(day, previous["refs"][day], fresh_id, deadline_monotonic)
                        refs[day] = previous["refs"][day]
                        proofs[day] = proof
                        day_catalogs[day] = fresh_id
            pending = {"rolling14": True, "target": digest([vector, merged_id, sorted(scope)]),
                "base": current_id, "refs": refs, "day_proofs": proofs,
                "day_catalogs": day_catalogs, "catalog": merged_id, "vector": vector}
            # No adopted day is stamped with the fresh context/proof.
            _atomic(pending_path, pending)
            for value in (catalog, merged):
                path = self.root / "catalogs" / (digest(value) + ".json")
                if not path.exists():
                    self._reserve(len(_json(value)))
                    _atomic(path, value)
            self._collect()
            recomputes = 0
            for day in sorted(scope):
                proof = {"epoch": vector["epoch"], "token": vector["dates"][day]}
                if proofs.get(day) == proof:
                    continue
                if recomputes >= max_recomputes or (deadline_monotonic is not None and
                        time.monotonic() >= deadline_monotonic):
                    return {"status": "pending", "recomputes": recomputes,
                        "completed": sum(proofs.get(d) == {"epoch": vector["epoch"],
                            "token": vector["dates"][d]} for d in scope), "total": len(scope), **status}
                with journal_log.span("history_day", "compile", day=day):
                    unit = compile_day(day)
                if unit["date"] != day or unit["context_epoch"] != catalog["context_epoch"]:
                    raise ValueError("compiler context mismatch")
                if set(unit["cells"]) != set(catalog["rows"]):
                    raise ValueError("compiler row set mismatch")
                refs[day] = self._write_checked_day(unit, fresh_id, deadline_monotonic)
                proofs[day] = proof
                day_catalogs[day] = fresh_id
                recomputes += 1
                _atomic(pending_path, pending)
                journal_log.event("history_day", "checkpoint", "written", day=day)
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return {"status": "pending", "recomputes": recomputes, **status}
            metadata = {key: value for key, value in status.items() if key != "dirty_dates"}
            approval = self._include_daily_sales(metadata, refs, day_catalogs)
            if revalidate() != vector:
                return {"status": "superseded", "recomputes": recomputes}
            edition = {"contract": CONTRACT, "storage_version": 2, "catalog": merged_id,
                "days": refs, "day_catalogs": day_catalogs, "day_proofs": proofs,
                "consumed": {"coverage": vector["coverage"], "epoch": vector["epoch"],
                    "dates": {day: p["token"] for day, p in proofs.items() if p["epoch"] == vector["epoch"]}},
                "rolling14": metadata}
            if old and "buyout_proxy_weeks" in old:
                # Keep the approved input for a future recompile, independently
                # of the short-lived proof of the originally repaired cells.
                edition["buyout_proxy_weeks"] = deepcopy(old["buyout_proxy_weeks"])
            if old and "group_repair" in old:
                # The claim describes repaired immutable objects, not fresh
                # compiler output. Derive the first retention map after repair;
                # later cycles may only retain its still-identical references.
                retained = old.get("group_repair_retained_days")
                if retained is None:
                    retained = {day: old["days"][day] for day, base_ref in
                        old["group_repair"]["base_objects"].items()
                        if day in old["days"] and old["days"][day] != base_ref}
                retained = {day: ref for day, ref in retained.items() if refs.get(day) == ref}
                if retained:
                    edition["group_repair"] = deepcopy(old["group_repair"])
                    edition["group_repair_retained_days"] = retained
            if old and "rating_repair" in old:
                retained = {day: deepcopy(claim) for day, claim in old["rating_repair"].items()
                            if refs.get(day) == claim.get("object_id")}
                if retained:
                    edition["rating_repair"] = retained
            if old and "source_repair" in old:
                # A source repair attests exact saved cells, not a new native
                # compilation. Retain each dated claim only with its object.
                retained = {day: deepcopy(claim) for day, claim in old["source_repair"].items()
                            if refs.get(day) == claim.get("object_id")}
                if retained:
                    edition["source_repair"] = retained
            edition_id = self._commit_rolling(edition, current_id, deadline_monotonic, approval, writer_fd)
            if edition_id is None:
                return {"status": "pending", "recomputes": recomputes, **status}
            pending_path.unlink(missing_ok=True)
            self._collect()
            return {"status": "published", "recomputes": recomputes, "edition_id": edition_id, **status}

    def _usage(self) -> int:
        return sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())

    def _reserve(self, additional: int) -> None:
        if self._usage() + additional > self.max_store_bytes:
            raise HistoryUnavailable("history_storage_limit")

    def group_candidate_preview(self, candidate, *, expected_current, expected_candidate,
                                deadline_monotonic=None):
        """Bounded read-only validation; no old day is relabelled or rewritten."""
        if self.root.resolve() == candidate.root.resolve():
            raise HistoryUnavailable("history_group_candidate_same_root")
        if (self._current() or {}).get("current") != expected_current:
            raise HistoryUnavailable("history_group_candidate_superseded")
        edition = candidate.edition(expected_candidate)
        if (candidate._current() or {}).get("current") != expected_candidate:
            raise HistoryUnavailable("history_group_candidate_superseded")
        if (candidate.root / "PENDING.json").exists():
            raise HistoryUnavailable("history_group_candidate_pending")
        catalog = _read(candidate.root / "catalogs" / (edition["catalog"] + ".json"))
        if digest(catalog) != edition["catalog"] or catalog.get("group_identity_contract") != "current_nomenclature_group_key_v1":
            raise HistoryUnavailable("history_group_candidate_catalog")
        old = self.edition(expected_current)
        if not set(old["days"]) <= set(edition["days"]):
            raise HistoryUnavailable("history_group_candidate_dates_missing")
        if any(v != edition["catalog"] for v in candidate.day_catalogs(edition).values()):
            raise HistoryUnavailable("history_group_candidate_mixed_catalog")
        validate_vector(edition["consumed"])
        if set(edition["consumed"]["dates"]) != set(edition["days"]):
            raise HistoryUnavailable("history_group_candidate_proof_incomplete")
        for day, object_id in edition["days"].items():
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                raise HistoryUnavailable("history_group_candidate_deadline")
            with closing(candidate._open_day(candidate.root / "objects" / (object_id + ".sqlite3"))) as conn:
                unit = json.loads(conn.execute("SELECT payload FROM metadata").fetchone()[0])
                cells = {}
                size = 0
                for rid, compressed in conn.execute("SELECT row_id,payload FROM cells ORDER BY row_id"):
                    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                        raise HistoryUnavailable("history_group_candidate_deadline")
                    decoder = zlib.decompressobj()
                    raw = decoder.decompress(compressed, 65537)
                    size += len(raw)
                    if not decoder.eof or len(raw) > 65536 or size > 64 * 1024**2:
                        raise HistoryUnavailable("history_cell_limit")
                    cell = json.loads(raw)
                    if len(cell) != 16:
                        raise HistoryUnavailable("history_cell_corrupt")
                    cells[rid] = cell
                unit["cells"] = cells
                if unit["date"] != day or unit["context_epoch"] != catalog["context_epoch"] or set(cells) != set(catalog["rows"]) or digest(unit) != object_id:
                    raise HistoryUnavailable("history_group_candidate_object_corrupt")
        claim = {"expected_current": expected_current, "candidate_edition": expected_candidate,
                 "candidate_root": str(candidate.root.resolve()), "target_root": str(self.root.resolve()),
                 "days": len(edition["days"]), "catalog": edition["catalog"],
                 "source_vector": digest(edition["consumed"])}
        return {"status": "preview", **claim, "preview_token": digest(claim)}

    def publish_group_candidate(self, candidate, *, expected_current, expected_candidate,
                                preview_token, revalidate, deadline_monotonic=None):
        """One explicit CAS publication after preview; old edition stays pinned."""
        import shutil
        with candidate._writer(), self._writer():
            preview = self.group_candidate_preview(candidate, expected_current=expected_current,
                expected_candidate=expected_candidate, deadline_monotonic=deadline_monotonic)
            if preview["preview_token"] != preview_token:
                raise HistoryUnavailable("history_group_candidate_preview_mismatch")
            edition = candidate.edition(expected_candidate)
            if revalidate() != edition["consumed"]:
                return {"status": "superseded", "last_good_retained": True}
            paths = [("catalogs", edition["catalog"] + ".json"),
                     ("editions", expected_candidate + ".json")]
            paths += [("objects", key + ".sqlite3") for key in set(edition["days"].values())]
            required = sum((candidate.root / folder / name).stat().st_size for folder, name in paths
                           if not (self.root / folder / name).exists())
            self._reserve(required + 4096)
            for folder, name in paths:
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                    return {"status": "pending", "last_good_retained": True}
                src, dst = candidate.root / folder / name, self.root / folder / name
                if dst.exists():
                    if src.read_bytes() != dst.read_bytes():
                        raise HistoryUnavailable("history_group_candidate_object_corrupt")
                    continue
                temp = dst.with_name(".building-" + uuid.uuid4().hex)
                try:
                    with src.open("rb") as source, temp.open("xb") as target:
                        shutil.copyfileobj(source, target, 1024 * 1024)
                        target.flush()
                        os.fsync(target.fileno())
                    os.chmod(temp, 0o600)
                    os.replace(temp, dst)
                    with _directory_fd(dst.parent) as fd:
                        os.fsync(fd)
                finally:
                    temp.unlink(missing_ok=True)
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return {"status": "pending", "last_good_retained": True}
            if revalidate() != edition["consumed"]:
                return {"status": "superseded", "last_good_retained": True}
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return {"status": "pending", "last_good_retained": True}
            _atomic(self.root / "CURRENT.json", {"current": expected_candidate, "previous": expected_current})
            self._collect()
            return {"status": "published", "edition_id": expected_candidate,
                    "previous_edition_id": expected_current, "recomputes": 0, "days": len(edition["days"])}

    def _collect(self, *, pin_ttl_seconds: int = 4 * 3600) -> None:
        """Worker-only bounded retention: current/previous, TTL pins, pending refs."""
        pointer = self._current() or {}
        keep = {pointer.get("current"), pointer.get("previous")}
        keep.update(entry["base_edition_id"] for entry in source_repair_pins(self.root).values())
        refs, catalogs, sales = set(), set(), set()
        now = time.time()
        for path in (self.root / "editions").glob("*.json"):
            if not _HASH.fullmatch(path.stem):
                continue
            if path.stem in keep or now - path.stat().st_mtime <= pin_ttl_seconds:
                edition = _read(path)
                refs.update(edition["days"].values())
                for binding in edition.get("rolling14", {}).get("daily_sales", {}).values():
                    sales.update((binding["ref"], binding.get("cell_ref")))
                catalogs.add(edition["catalog"])
                catalogs.update(self.day_catalogs(edition).values())
            else:
                path.unlink()
        pending_path = self.root / "PENDING.json"
        if pending_path.exists():
            refs.update(_read(pending_path).get("refs", {}).values())
        for folder, suffix, retained in (("objects", ".sqlite3", refs), ("catalogs", ".json", catalogs),
                                         ("daily-sales", ".json", sales)):
            for path in (self.root / folder).glob("*" + suffix):
                if _HASH.fullmatch(path.stem) and path.stem not in retained:
                    # Pending catalog is protected until its edition publishes.
                    if folder == "catalogs" and pending_path.exists():
                        continue
                    path.unlink()

    @staticmethod
    def _open_day(path: Path):
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        conn.execute("PRAGMA query_only=ON")
        return conn

    def read_catalog(self, catalog_id: str) -> dict:
        """Validated immutable catalog; caching is opt-in for the HTTP reader."""
        path = self.root / "catalogs" / (catalog_id + ".json")
        def load():
            value = _read(path)
            if digest(value) != catalog_id:
                raise HistoryUnavailable("history_catalog_corrupt")
            return value
        return self._read_cache.load(path, load) if self._read_cache is not None else load()

    def _read_day_metadata(self, object_id: str) -> dict:
        path = self.root / "objects" / (object_id + ".sqlite3")
        def load():
            with closing(self._open_day(path)) as conn:
                return json.loads(conn.execute("SELECT payload FROM metadata").fetchone()[0])
        return self._read_cache.load(path, load) if self._read_cache is not None else load()

    def read(self, *, date_from: str, date_to: str, scope: str = "summary",
             row_ids: list[str] | None = None, group_id: str | None = None,
             exclude_metrics: frozenset[str] = frozenset(), projection=None,
             offset: int = 0, limit: int = 128, edition_id: str | None = None,
             deadline_monotonic: float | None = None, business_today: str | None = None) -> dict:
        days = dates_between(date_from, date_to, limit=self.max_days)
        if scope not in {"summary", "sku", "total", "group", "catalog"} or not 1 <= limit <= self.max_rows or offset < 0:
            raise ValueError("invalid history read scope")
        if row_ids is not None and len(set(row_ids)) > self.max_rows:
            raise ValueError("history row limit exceeded")
        edition = self.edition(edition_id)
        actual_id = digest(edition)
        missing_days = set(days) - set(edition["days"])
        # The HTTP reader may show an unpublished tail through business today.
        # Saved dates stay exact; internal gaps and future dates still refuse.
        # Calls without business_today retain the strict storage contract.
        last_saved_day = max(edition["days"], default="")
        if missing_days and not (business_today is not None and last_saved_day
                and all(last_saved_day < day <= business_today for day in missing_days)):
            raise HistoryUnavailable("history_date_unavailable")
        catalog = self.read_catalog(edition["catalog"])
        def check_deadline():
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                raise HistoryUnavailable("history_read_deadline")
        check_deadline()
        members, availability = set(), {}
        source_provenance_by_day = {}
        from packages.application.fulfillment_history import has_capital
        fulfillment, retention = {}, {}
        day_catalogs = self.day_catalogs(edition)
        catalogs = {edition["catalog"]: catalog}
        def day_catalog(day):
            catalog_id = day_catalogs[day]
            if catalog_id not in catalogs:
                catalogs[catalog_id] = self.read_catalog(catalog_id)
            return catalogs[catalog_id]
        # One connection at a time; metadata is bounded by the shared catalog.
        for day in days:
            check_deadline()
            if day in missing_days:
                availability[day] = False
                continue
            meta = self._read_day_metadata(edition["days"][day])
            if meta["date"] != day or meta["context_epoch"] != day_catalog(day)["context_epoch"]:
                raise HistoryUnavailable("history_day_context_mismatch")
            if not set(meta["members"]) <= set(day_catalog(day)["rows"]):
                raise HistoryUnavailable("history_day_members_invalid")
            members.update(meta["members"])
            availability[day] = meta["accepted_ready_available"]
            if "publication_retention" in meta:
                retention[day] = meta["publication_retention"]["reasons"]
            if "fulfillment" in meta:
                fulfillment[day] = deepcopy(meta["fulfillment"])
            elif has_capital(meta):
                # Legacy objects are immutable. This is a read-time notice,
                # not a proof of the new method or permission to recompile.
                fulfillment[day] = dict(date=day, state="retained", reason="legacy_requires_review",
                                        retained_object=edition["days"][day])
            source_provenance_by_day[day] = meta.get("source_metric_provenance", {})
        if projection is not None:
            catalog = projection.select(catalog, members)
        selected = [rid for rid in catalog["order"] if rid in members]
        if exclude_metrics:
            # Apply before pagination so archived rows leave no holes or inflated totals.
            selected = [rid for rid in selected if
                        catalog["rows"][rid]["values"]["metric_key"][0] not in exclude_metrics]
        order_by_id = {rid: i for i, rid in enumerate(selected, 1)}
        scope_totals = {"summary": 0, "sku": 0, "total": 0, "group": 0}
        sku_group_totals = {}
        for rid in selected:
            row = catalog["rows"][rid]
            if row["row_kind"] == "sku":
                scope_totals["sku"] += 1
                group = row.get("group_id", "")
                sku_group_totals[group] = sku_group_totals.get(group, 0) + 1
            elif row["row_kind"] in {"total", "group"}:
                scope_totals["summary"] += 1
                scope_totals[row["row_kind"]] += 1
        selected = [rid for rid in selected if (
            catalog["rows"][rid]["row_kind"] in {"total", "group"} if scope == "summary"
            else catalog["rows"][rid]["row_kind"] == scope)]
        if row_ids is not None:
            wanted = set(row_ids)
            selected = [rid for rid in selected if rid in wanted]
        if group_id is not None:
            selected = [rid for rid in selected if catalog["rows"][rid]["group_id"] == group_id]
        total = len(selected)
        selected = selected[offset:offset + limit]
        rows = {rid: {**(deepcopy(catalog["rows"][rid]) if self._read_cache is not None
                        else catalog["rows"][rid]), "row_order": order_by_id[rid],
                      "cells": {}} for rid in selected}
        for rid in selected:
            # A dated replacement supersedes the original diagnostic, including
            # its potentially large issue list, before reply budgeting.
            dated = {day: provenance[rid] for day, provenance in source_provenance_by_day.items()
                     if rid in provenance and not (day in edition.get("rolling14", {}).get("daily_sales", {})
                     and provenance[rid].get("contract") == "wb_daily_sales_coverage_v1")}
            if dated:
                rows[rid]["source_provenance_by_date"] = deepcopy(dated) if self._read_cache is not None else dated
        extra = set(selected).intersection(projection.projected) if projection is not None else set()
        native = [rid for rid in selected if rid not in extra]
        response_bytes = len(_json(rows))
        for day in days:
            check_deadline()
            if not selected:
                break
            if day in missing_days:
                reason = ("За текущий день ещё нет сохранённых данных. Текущий день предварительный."
                    if day == business_today else
                    "За этот день нет сохранённых данных. Обновление истории не завершено.")
                for rid in selected:
                    cell = [None, "—", "number", None, "", "unavailable", "muted", reason,
                            "unavailable", "Нет сохранённых данных", reason, "unavailable", None, "", "", ""]
                    rows[rid]["cells"][day] = cell
                    response_bytes += len(_json(cell)) + 64
                    if response_bytes > self.max_reply_bytes:
                        raise HistoryUnavailable("history_reply_limit")
                continue
            original_rows = day_catalog(day)["rows"]
            if extra:
                additional = projection.cells(day, edition["days"][day], day_catalogs[day], extra)
                for rid in extra:
                    cell = additional[rid]
                    rows[rid]["cells"][day] = cell
                    response_bytes += len(_json(cell)) + 64
                    if response_bytes > self.max_reply_bytes:
                        raise HistoryUnavailable("history_reply_limit")
            expected = set(native) & set(original_rows)
            with closing(self._open_day(self.root / "objects" / (edition["days"][day] + ".sqlite3"))) as conn:
                placeholders = ",".join("?" for _ in native)
                cells = conn.execute("SELECT row_id,payload FROM cells WHERE row_id IN (" + placeholders + ")", native)
                found = 0
                for rid, payload in cells:
                    check_deadline()
                    decoder = zlib.decompressobj()
                    decoded = decoder.decompress(payload, 65537)
                    if len(decoded) > 65536 or not decoder.eof:
                        raise HistoryUnavailable("history_cell_limit")
                    cell = json.loads(decoded)
                    response_bytes += len(decoded) + len(_json(cell[1])) + 64
                    if response_bytes > self.max_reply_bytes:
                        raise HistoryUnavailable("history_reply_limit")
                    if not isinstance(cell, list) or len(cell) != 16:
                        raise HistoryUnavailable("history_cell_corrupt")
                    rows[rid]["cells"][day] = cell
                    found += 1
                if found != len(expected) or any(rid not in expected and
                        day in rows[rid]["cells"] for rid in native):
                    raise HistoryUnavailable("history_day_rows_missing")
            for rid in native:
                # A newer start declaration must never mask an already saved
                # observation. Only a truly absent original row is synthesized.
                if rid not in original_rows:
                    reason = "Метрика в этой версии истории ещё не отслеживалась."
                    rows[rid]["cells"][day] = [None, "—", "number", None, "", "unavailable",
                        "muted", reason, "not_tracked", "Не отслеживалась", reason,
                        "not_tracked", None, "", "", ""]
                    if rid not in original_rows:
                        response_bytes += len(_json(rows[rid]["cells"][day])) + 64
                        if response_bytes > self.max_reply_bytes:
                            raise HistoryUnavailable("history_reply_limit")
            if day in edition.get("rolling14", {}).get("daily_sales", {}):
                from packages.application.vitrina_daily_sales_history import overlay
                overlay(self, edition, rows, day)
        for row in rows.values():
            values = row["values"]
            terms = [str(values.get(k, [""])[0] or "")
                     for k in ("scope_label", "metric_label", "group", "section", "nm_id")]
            displays = [str(row["row_order"])] + [values[c["id"]][1]
                for c in catalog["columns"] if c["id"] != "row_order"]
            displays += [row["cells"][day][1] for day in days]
            row["search_text"] = " ".join(v for v in terms + displays if v not in {"", "—"})
        result = {"contract": CONTRACT, "edition_id": actual_id, "scope": scope,
            "dates": days, "availability": availability, "unmaterialized_dates": sorted(missing_days),
            "total_rows": total,
            "scope_totals": scope_totals, "sku_group_totals": sku_group_totals,
            "offset": offset, "rows": list(rows.values()), "next_offset": (
                offset + len(selected) if offset + len(selected) < total else None),
            "archive_status": {k: v for k, v in edition.get("rolling14", {}).items() if k != "daily_sales"}}
        if fulfillment:
            result["fulfillment_by_date"] = fulfillment
        if retention:
            # Do not expose hidden rows or multiply issue lists across pages.
            decisions = {day: dict(date=day, reasons=shown) for day, reasons in retention.items()
                         if (shown := {rid: reasons[rid] for rid in selected if rid in reasons})}
            if decisions:
                result["archive_status"]["publication_retention"] = decisions
        if len(_json(result)) > self.max_reply_bytes:
            raise HistoryUnavailable("history_reply_limit")
        return result


def import_finished_table(store: HistoryStore, table: dict, *, accepted_ready: dict[str, bool]) -> dict:
    """Local benchmark import of an already-finished indexed table, no evaluator.

    Membership is the supplied range's row catalog; this proves storage/read
    cost only, not native independent-day compilation or production adapters.
    """
    from packages.application.web_vitrina_history_compiler import unpack_table
    catalog, cells = unpack_table(table)
    days = [c["id"][5:] for c in table["columns"] if c["id"].startswith("date:")]
    if set(accepted_ready) != set(days):
        raise ValueError("explicit dated availability required")
    catalog["order"] = [r["row_id"] for r in table["rows"]]
    catalog["context_epoch"] = digest(catalog)
    units = {day: {"contract": CONTRACT, "date": day,
        "context_epoch": catalog["context_epoch"], "accepted_ready_available": accepted_ready[day],
        "members": list(catalog["order"]),
        "cells": {rid: dated[day] for rid, dated in cells.items()}} for day in days}
    vector = {"coverage": "complete_frozen_native_v1", "epoch": catalog["context_epoch"],
        "dates": {day: digest(unit) for day, unit in units.items()}}
    return store.update(vector=vector, catalog=catalog, compile_day=units.__getitem__,
                        revalidate=lambda: vector)
