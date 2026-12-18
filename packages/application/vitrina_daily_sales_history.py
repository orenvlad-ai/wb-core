"""Publish just the diagnostic row with an immutable history edition.

Finance has fourteen *closed* days. History's native window includes today.
An optional, content-addressed set of finished cells can also amend the
fourteenth closed day or an explicitly reprojected older batch. No native
day proof, close receipt, membership or adjacent value is rewritten.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
import re
import subprocess
import sys
import uuid

from packages.application import vitrina_daily_sales as sales
from packages.application import vitrina_daily_sales_receipt as receipt
from packages.application.wb_finance_daily import daily_block_from_env, closed_daily_dates

KEY = "daily_sales"


def _metric(row):
    return (row.get("values", {}).get("metric_key") or [""])[0]


def _dated_groups(meta, rows, members):
    """Only use the dated object's own catalog. A union can include retired SKUs."""
    quality = meta.get("source_metric_quality") or {}
    if "dated_scope" in quality:
        scope = quality["dated_scope"]
        if (quality.get("date") == meta["date"] and quality.get("scope_sha256") == sales.fingerprint(scope)
                and sorted(n for group in scope.get("groups", {}).values() for n in group) == scope.get("nm_ids")):
            return scope["groups"]
        return {}
    # The first native publication predates the retained dated_scope. Require
    # complete, unique membership of this exact SKU family on that date.
    roster = {key.split("|", 1)[0] for key in members if key.startswith("SKU:")}
    groups = {}
    for key in sorted(roster):
        rid = key + "|" + sales.SKU
        item = rows.get(rid, {})
        group = item.get("group_id", "")
        if (rid not in members or item.get("row_kind") != "sku" or not group.startswith("group:")
                or str(item["values"]["nm_id"][0]) != key[4:]):
            return {}
        groups.setdefault(group, []).append(key[4:])
    return groups


def _scope(row, rid, meta, groups):
    if row["row_kind"] == "total":
        return None
    if row["row_kind"] == "sku":
        return [row["values"]["nm_id"][0]]
    # The current catalog is not evidence of a historical group.
    group = meta.get("source_metric_provenance", {}).get(rid, {})
    if group.get("contract") == sales.CONTRACT and "members" in group:
        return group["members"]
    return groups.get(row.get("group_id"), [])


def _projection(day, fact, meta, rows):
    from packages.application.web_vitrina_gravity_table_adapter import _renderer_id
    from packages.application.web_vitrina_view_model import _resolve_cell_kind_and_formatter, _display_text
    members = set(meta["members"])
    groups = _dated_groups(meta, rows, members)
    result = {}
    for rid, row in rows.items():
        if rid not in members:
            continue
        scope = _scope(row, rid, meta, groups)
        value, detail = sales.cell(fact, day, scope)
        kind, fmt = _resolve_cell_kind_and_formatter(column_id="date:" + day, value=value, row_format="rub")
        fields = [value, _display_text(value), kind, fmt, _renderer_id(cell_kind=kind, formatter_id=fmt),
                  detail["state"], detail["tone"], detail["reason"], "", "", "", "", None, "", "", ""]
        result[rid] = [fields, detail["source_provenance"]]
    return {"contract": sales.CONTRACT, "day": day, "cells": result}


def _versions(block, dates):
    """Small change detector only. It never admits an amount."""
    with closing(block._connect_daily_read(pin_cost=False)) as conn:
        conn.execute("BEGIN")
        table = block._raw_pointer_table(conn)
        batches = table.removesuffix("wb_finance_daily_pointers") + "wb_finance_daily_batches"
        params = (block.seller_id, min(dates), max(dates))
        rows = conn.execute(f"""WITH days AS (
                SELECT report_day FROM {table} WHERE seller_id=? AND report_day BETWEEN ? AND ?
                UNION SELECT report_day FROM wb_finance_daily_sync
                 WHERE seller_id=? AND report_day BETWEEN ? AND ?)
            SELECT d.report_day,p.batch_id,p.content_hash,p.row_count,
            b.terminal_status,b.content_hash,b.row_count,s.status,s.batch_id,s.content_hash,s.raw_row_count,
            a.batch_id,a.content_hash,a.raw_row_count,a.formula_version,a.classifier_version,
            a.allocation_dependency_hash,a.cost_state_hash,a.cost_source_hash,
            CASE WHEN json_valid(a.coverage_json)
                 THEN coalesce(json_extract(a.coverage_json,'$.vitrina_sales.digest'),
                               json_extract(a.coverage_json,'$.vitrina_sales.invalid')) END
            FROM days d LEFT JOIN {table} p ON p.seller_id=? AND p.report_day=d.report_day
            LEFT JOIN {batches} b ON p.batch_id=b.batch_id
              AND p.report_day=b.report_day AND p.seller_id=b.seller_id
            LEFT JOIN wb_finance_daily_sync s ON s.seller_id=? AND s.report_day=d.report_day
            LEFT JOIN wb_finance_daily_aggregates a ON a.seller_id=? AND a.report_day=d.report_day""",
            (*params, *params, block.seller_id, block.seller_id, block.seller_id))
        return {r[0]: (sales.fingerprint(list(r)), r[-1] is not None)
                for r in rows if r[0] in dates}


def _changes(block, now, days, previous):
    visible = {d.isoformat() for d in closed_daily_dates(now)} & days
    versions = _versions(block, days)
    changed = {d for d, (token, current) in versions.items()
               if (d in previous or current) and previous.get(d, {}).get("source") != token}
    changed.update(d for d in previous if d in days and d not in versions and previous[d].get("source"))
    return visible, changed, versions


def _admission(fact):
    return fact.get("checked") or fact["status"]


def _unchecked(block, visible, previous):
    admitted = sales.admission_for(block)
    return {day for day in visible if not admitted.get(day)
            or previous.get(day, {}).get("admission") != admitted[day]}


def _confirmed(store, day, entry, checked=None):
    if "cell_ref" not in entry:  # Legacy edition, or an unavailable cell.
        return True
    key = entry.get("ref")
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        return False
    path = store.root / "daily-sales" / (key + ".json")
    try:
        def load():
            receipt = json.loads(path.read_bytes())
            if sales.fingerprint(receipt) != key:
                raise ValueError("daily sales approval")
            return receipt["refs"]
        if checked is not None and key in checked:
            refs = checked[key]
        else:
            refs = store._read_cache.load(path, load) if store._read_cache is not None else load()
            if checked is not None:
                checked[key] = refs
        return refs.get(day) == entry["cell_ref"]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _retry(store, previous):
    # A publication interrupted after CURRENT may include a corrected date
    # outside the rolling window. Read each small receipt once, no Finance scan.
    checked = {}
    return {day for day, item in previous.items()
            if not item.get("ref") or not _confirmed(store, day, item, checked)}


class _Approval:
    """One small receipt per publication, independent of the native edition.

    Until the pointer has actually switched and the sources still match,
    readers (including pinned ones) see a local stale indication. Never issue
    an abandoned receipt on retry, even for byte-identical prices.
    """
    def __init__(self, store, runtime_dir, stamp, results, guarded):
        self.store, self.runtime_dir, self.stamp = store, runtime_dir, stamp
        self.results, self.guarded = results, guarded

    def current(self):
        return self.stamp and self.stamp == sales.source_stamp(self.runtime_dir)

    def bind(self):
        refs = {d: self.results[d].get("cell_ref", self.results[d]["ref"]) for d in self.guarded}
        self.receipt = {"id": uuid.uuid4().hex, "refs": refs}
        key = sales.fingerprint(self.receipt)
        self.path = self.store.root / "daily-sales" / (key + ".json")
        # Pre-approval readers understand only ref and must never follow it
        # directly to an unconfirmed amount, even on a rollback by edition ID.
        for day, cell_ref in refs.items():
            self.results[day] = {**self.results[day], "ref": key, "cell_ref": cell_ref}

    def confirm(self, writer_fd):
        from packages.application.web_vitrina_history_store import _atomic, _directory_fd
        try:
            sources = sales.source_files(self.runtime_dir)
            expected = receipt.file_versions(*sources)
            if self.stamp != sales.fingerprint(expected):
                return
            key = self.path.stem
            staged = self.path.with_name(receipt.staging_name(key))
            with _directory_fd(self.path.parent) as folder:
                try:
                    # Neither writing nor flushing the staged receipt excludes
                    # source writers. Only the final, no-replace link does.
                    _atomic(staged, self.receipt)
                    subprocess.run([sys.executable, "-I", "-S", "-B", receipt.__file__],
                                   input=json.dumps([os.getpid(), writer_fd, folder, key, sources, expected]).encode(),
                                   pass_fds=(writer_fd, folder), check=True, timeout=2)
                finally:
                    staged.unlink(missing_ok=True)
                os.fsync(folder)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            # Missing approval is fail-closed for this row only.
            pass


def needs_refresh(store, edition, runtime, now):
    """The owned worker normally skips even the status writer on an unchanged base."""
    if not edition or not edition["days"]:
        return False
    previous = edition.get("rolling14", {}).get(KEY, {})
    try:
        rows = store.read_catalog(edition["catalog"])["rows"]
        metric_ids = {rid for rid, row in rows.items() if _metric(row) in sales.METRICS}
        if not metric_ids:
            return False
        # The first transition must also replace a weekly value when Finance
        # has no batch at all. Days predating the metric need no new edition.
        for closed in closed_daily_dates(now):
            day = closed.isoformat()
            if day in edition["days"] and day not in previous:
                meta = store._read_day_metadata(edition["days"][day])
                if metric_ids.intersection(meta["members"]):
                    return True
        block = daily_block_from_env(runtime.runtime_dir)
        visible, changed, versions = _changes(block, now, set(edition["days"]), previous)
        if changed or _retry(store, previous):
            return True
        # A late valuation can invalidate an aggregate before Finance completes
        # the repair. The raw pointer and all stored tokens are then unchanged.
        unchecked = _unchecked(block, visible & versions.keys() & previous.keys(), previous)
        for day, fact in sales.load_days(block, unchecked).items():
            if previous[day].get("admission") != _admission(fact):
                return True
        return False
    except Exception:
        # An optional source failure can hide an old value. It must not hide the
        # native edition or make the rest of the day's metrics pending.
        return not previous or any(item.get("ref") for item in previous.values())


def prepare_writer(runtime, now, old, writable, dirty, *, store):
    """Read Finance before the History writer lock, once per native portion.

    The cycle supplies short per-date checksums. Only changed/uncertified
    projections need inspection. No financial rows are sent to the child.
    """
    previous = (old or {}).get("rolling14", {}).get(KEY, {})
    dates = set((old or {}).get("days", {})) | set(writable)
    try:
        stamp = sales.source_stamp(runtime.runtime_dir)
        block = daily_block_from_env(runtime.runtime_dir)
        visible, changed, versions = _changes(block, now, dates, previous)
        retry = _retry(store, previous) & dates
        candidates = (changed | retry | (visible - previous.keys()) |
                      _unchecked(block, visible & versions.keys(), previous) |
                      (set(dirty) & (visible | previous.keys())))
        facts = sales.load_days(block, candidates)
        targets = changed | retry | {d for d in candidates if d not in previous or
            previous[d].get("admission") != _admission(facts[d])}
    except Exception:
        def unavailable(*args):
            raise ValueError("daily sales source unavailable")
        return unavailable

    def writer(store, refs, catalogs, prior):
        if previous != prior:
            raise ValueError("daily sales edition changed")
        # Rebind an updated READY to its own dated membership.
        apply = {d for d in candidates if d in refs and
                 (d in targets or previous.get(d, {}).get("day") != refs[d])}
        results = _publish(store, refs, catalogs, prior, versions, apply, facts)
        # Cover copied admissions as well as new cells, including a confirmed
        # zero. An untouched archive date is outside this publication's scope.
        guarded = {day for day in (visible | apply) & results.keys()
                   if re.fullmatch(r"[a-f0-9]{64}", results[day].get("admission", ""))}

        approval = _Approval(store, runtime.runtime_dir, stamp, results, guarded) if guarded else None
        return results, approval
    return writer


def _publish(store, refs, catalogs, previous, versions, targets, facts):
    from packages.application.web_vitrina_history_store import _atomic, _json
    rows_by_catalog = {}
    def rows_for(day):
        identity = catalogs[day]
        if identity not in rows_by_catalog:
            rows_by_catalog[identity] = {rid: row for rid, row in store.read_catalog(identity)["rows"].items()
                                         if _metric(row) in sales.METRICS}
        return rows_by_catalog[identity]

    if not refs or (not previous and not rows_for(max(refs))):
        return {}
    results = {d: prior for d, prior in previous.items() if d in refs and d not in targets}
    if not targets:
        return results
    folder = store.root / "daily-sales"
    folder.mkdir(mode=0o700, exist_ok=True)
    pending = {}
    for day in sorted(targets):
        rows = rows_for(day)
        if not rows:
            continue
        meta = store._read_day_metadata(refs[day])
        value = _projection(day, facts[day], meta, rows)
        if not value["cells"]:
            continue
        identity = sales.fingerprint(value)
        path = folder / (identity + ".json")
        if not path.exists() or path.read_bytes() != _json(value):
            pending[path] = value
        results[day] = {"day": refs[day], "source": versions.get(day, ("", False))[0],
                        "admission": _admission(facts[day]), "ref": identity}
    if pending:
        store._reserve(sum(len(_json(v)) for v in pending.values()) + 65536)
        for path, value in pending.items():
            _atomic(path, value)
    return results


def _cells(store, edition, day):
    entry = edition.get("rolling14", {}).get(KEY, {}).get(day)
    if entry is None or not _confirmed(store, day, entry):
        return None
    try:
        ref = entry.get("cell_ref", entry["ref"])
        if entry["day"] != edition["days"][day] or not re.fullmatch(r"[a-f0-9]{64}", ref):
            raise ValueError("daily sales binding")
        path = store.root / "daily-sales" / (ref + ".json")
        def load():
            data = json.loads(path.read_bytes())
            if data["day"] != day or data["contract"] != sales.CONTRACT or sales.fingerprint(data) != ref:
                raise ValueError("daily sales revision")
            return data["cells"]
        return store._read_cache.load(path, load) if store._read_cache is not None else load()
    except (OSError, ValueError, TypeError, KeyError):
        return None


def read_issues(store, *, day, edition_id, row_id, offset, limit):
    """Return one bounded page from exactly the edition that painted this cell."""
    from packages.application.web_vitrina_history_store import HistoryUnavailable
    if not edition_id or not row_id or not 0 <= offset or not 1 <= limit <= 128:
        raise ValueError("invalid diagnostic range")
    edition = store.edition(edition_id)
    cells = _cells(store, edition, day)
    if not cells or row_id not in cells:
        raise HistoryUnavailable("daily_sales_revision_unavailable")
    proof = cells[row_id][1]
    issues = proof.get("issues", [])
    if offset >= len(issues):
        raise ValueError("invalid diagnostic offset")
    return {"edition_id": edition_id, "day": day, "row_id": row_id, "version": proof.get("version"),
            "offset": offset, "count": len(issues), "issues": issues[offset:offset + limit]}


def overlay(store, edition, rows, day):
    """Only finished observations for this pinned edition, never a live Finance read."""
    selected = {rid: row for rid, row in rows.items() if _metric(row) in sales.METRICS}
    entry = edition.get("rolling14", {}).get(KEY, {}).get(day)
    if not selected or entry is None:
        return
    cells = _cells(store, edition, day)
    for rid, row in selected.items():
        if row["cells"][day][11] == "not_tracked":
            continue
        if cells is None:
            status = "error" if _confirmed(store, day, entry) else "stale"
            reason = sales.MESSAGES[status]
            fields = [None, "—", "unknown", "unknown_default", "renderer:unknown:unknown_default",
                      "unavailable", "warning", reason, "", "", "", "", None, "", "", ""]
            proof = {"contract": sales.CONTRACT, "day": day, "status": status, "note": reason}
        elif rid in cells:
            fields, proof = cells[rid]
            fields, proof = list(fields), dict(proof)
            if len(proof.get("issues", [])) > 8:
                proof["issue_count"] = len(proof.pop("issues"))
            elif "issues" in proof:
                proof["issues"] = [dict(item) for item in proof["issues"]]
        else:
            continue
        row["cells"][day] = fields
        row.setdefault("source_provenance_by_date", {})[day] = proof
