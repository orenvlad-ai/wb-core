"""One-submit adapter for explicitly reviewed, dated management estimates.

Defaults to preview. The optional scoped publication also records its actual
Ready successor in the same transaction, without changing the accounting book.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.ready_publication import ExpectedReady, replace_ready
from packages.application.calculation_parameters import PROXY_BLOCK_KEY, _parameters_from_row as parameters3
from packages.application.calculation_parameters_v4 import PROXY_V4_BLOCK_KEY, _parameters_from_row as parameters4
from packages.application.warehouse_sync_lock import warehouse_sync_lock
from packages.application.warehouse_functional_lock import warehouse_functional_job_lock
from packages.application.web_vitrina_management_history import digest, project, project_complete_day, data_sheet, non_target_digest, capture_current_cost_source, SOURCE, recalculate_dated_proxy


@contextmanager
def readonly(path: Path):
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        yield conn
    finally:
        conn.close()


def private_json(path: Path, value: Any) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        json.dump(value, handle, ensure_ascii=False, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())


def scoped_parent(conn, request, before):
    """Pin a completed publisher by its exact after-image, never by book id alone."""
    from packages.application.ready_publication import digest as ready_digest
    parent = request['ready_parent']
    row = conn.execute("""SELECT kind,book_version,after_digest FROM sheet_vitrina_v1_ready_publications
        WHERE operation_id=? AND attempt_id=? AND bundle_version=? AND as_of_date=?
        AND ready_required=1 AND state='complete'""", (parent['operation_id'], parent['attempt_id'],
        before['bundle_version'], before['as_of_date'])).fetchone()
    if (not row or row[0] not in ('ready', 'book_ready') or not row[1]
            or row[2] != ready_digest(before['plan_json']) or not request.get('approval_reference')):
        raise ValueError('scoped-ready-parent-unproven')
    return dict(operation_id=parent['operation_id'], attempt_id=parent['attempt_id'],
                book_version=row[1], after_digest=row[2])


def scoped_receipt(conn, *, expected, after, operation, kind, inputs):
    """Same transaction as replace_ready. No book command or new quantity capture."""
    from packages.application.ready_publication import complete_publication, digest as ready_digest, record_intent
    now = datetime.now(timezone.utc).isoformat()
    book = inputs['parent']['book_version']
    record_intent(conn, operation_id=operation, attempt_id='1', kind=kind, expected=expected,
                  inputs=inputs, expected_book=book, book_required=False, ready_required=True, created_at=now)
    complete_publication(conn, operation_id=operation, attempt_id='1', book_version=book,
                         after_digest=ready_digest(after), finished_at=now)


def scoped_confirmed(conn, operation, kind, inputs, after):
    from packages.application.ready_publication import canonical, digest as ready_digest
    return conn.execute("""SELECT 1 FROM sheet_vitrina_v1_ready_publications
        WHERE operation_id=? AND attempt_id='1' AND kind=? AND inputs_json=? AND after_digest=?
        AND book_version=? AND book_required=0 AND ready_required=1 AND state='complete'""",
        (operation, kind, canonical(inputs), ready_digest(after), inputs['parent']['book_version'])).fetchone() is not None


def scoped_undo(conn, operation, kind, inputs, after):
    """Restore the original receipt as the book's latest completed publication."""
    if not scoped_confirmed(conn, operation, kind, inputs, after):
        raise ValueError('scoped-rollback-receipt-drift')
    conn.execute("""UPDATE sheet_vitrina_v1_ready_publications SET state='rolled_back'
        WHERE operation_id=? AND attempt_id='1' AND kind=? AND state='complete'""", (operation, kind))


class WebVitrinaManagementHistoryAdapter:
    def target(self, request: dict[str, Any]) -> tuple[Path, Path]:
        runtime = Path(request["runtime_dir"]).resolve()
        manifest = json.loads((runtime / "storage_generation_manifest.json").read_text())
        if manifest["canonical_source"] != "split" or manifest["manifest_sha256"] != request["storage_manifest_sha256"]:
            raise ValueError("storage-authority-mismatch")
        db = (runtime / manifest["operational"]["relative_path"]).resolve()
        if not db.is_relative_to(runtime / "generations") or not db.is_file():
            raise ValueError("storage-target-invalid")
        actual = (runtime.parent / "app" / ".wb-core-runtime-sha").read_text().strip()
        if actual != request["runtime_sha"] or len(actual) != 40:
            raise ValueError("runtime-sha-mismatch")
        return runtime, db

    def build(self, request: dict[str, Any], operation_id: str, conn: Any) -> dict[str, Any]:
        if request.get('reconcile_recovered_accounting') is True:
            from packages.application.management_accounting_reconciliation import build
            return build(request,operation_id,conn)
        source = request["source"]
        days = sorted(set(request["dates"]))
        last_known = request.get('last_known_as_of') is True
        source_day = date.fromisoformat(source["column_date"]) if not last_known else None
        if not days or len(days) > 31 or (not last_known and any(date.fromisoformat(d) > source_day for d in days)):
            raise ValueError("estimate-date-scope-invalid")
        if digest(source) != request["source_sha256"]:
            raise ValueError("frozen-source-digest-mismatch")
        proxy_only = request.get('recalculate_proxy_only') is True
        if last_known:
            from packages.business_time import current_business_date_iso
            from packages.application.vitrina_last_known_cost import capture_source
            today = current_business_date_iso(datetime.now(timezone.utc))
            if (proxy_only or request.get('current_only') or request.get('complete_day_sources')
                    or any(date.fromisoformat(d) >= date.fromisoformat(today) for d in days)):
                raise ValueError('last-known-cost-requires-past-dates-only')
            active = conn.execute('SELECT bundle_version FROM registry_upload_current_state WHERE slot=1').fetchone()
            if active is None or active[0] != source['bundle_version']:
                raise ValueError('last-known-cost-active-bundle-required')
            current = capture_source(request['runtime_dir'], dates=days, bundle_version=source['bundle_version'])
            if digest(current) != request['source_sha256']:
                raise ValueError('last-known-cost-source-drift')
        elif proxy_only:
            from packages.business_time import current_business_date_iso
            if (request.get('current_only') or request.get('complete_day_sources') or source['costs']
                    or source['column_date'] != current_business_date_iso(datetime.now(timezone.utc))):
                raise ValueError('proxy-only-repair-scope-invalid')
            if any(d >= source['column_date'] for d in days):
                raise ValueError('proxy-only-repair-requires-past-date')
        elif request.get('current_only'):
            from packages.business_time import current_business_date_iso
            now=datetime.now(timezone.utc)
            if days != [current_business_date_iso(now)]: raise ValueError('current-repair-date-mismatch')
            path=Path(conn.execute('PRAGMA database_list').fetchone()[2])
            current=capture_current_cost_source(path,scopes=sorted(k.split('|')[0] for k in source['costs'] if k.startswith('SKU:')),
                bundle_version=source['bundle_version'],now=now)
            if digest(current)!=request['source_sha256']: raise ValueError('current-source-cas-drift')
        elif any(d >= source['column_date'] for d in days):
            raise ValueError('historical-repair-must-precede-source-date')
        for key, cell in ({} if last_known else source["costs"]).items():
            if cell.get("source") != "official_fbs_management_inventory_v1" or cell.get("source_as_of_date") != str(source_day):
                raise ValueError("frozen-source-provenance-invalid")
            number = Decimal(cell["management_value"])
            if not number.is_finite() or number < 0:
                raise ValueError("frozen-source-cost-invalid")
        placeholders = ','.join('?' for _ in days)
        records = [dict(r) for r in conn.execute(
            "SELECT * FROM sheet_vitrina_v1_ready_snapshots snapshot WHERE bundle_version=? AND EXISTS ("
            "SELECT 1 FROM json_each(snapshot.plan_json,'$.date_columns') d WHERE d.value IN ("+placeholders+")) ORDER BY bundle_version,as_of_date",
            (source['bundle_version'], *days))]
        if len(records)>64 or sum(len(r['plan_json']) for r in records)>64*1024*1024:
            raise ValueError('bounded-snapshot-budget-exceeded')
        params, param_records = {}, []
        for day in days:
            selected = []
            for table, block, parse in (("sheet_vitrina_v1_calculation_parameter_versions", PROXY_BLOCK_KEY, parameters3),
                ("sheet_vitrina_v1_proxy_v4_parameter_versions", PROXY_V4_BLOCK_KEY, parameters4)):
                row = conn.execute("SELECT * FROM " + table + " WHERE block_key=? AND effective_date<=? ORDER BY effective_date DESC,revision DESC,created_at DESC LIMIT 1", (block, day)).fetchone()
                if row is None:
                    raise ValueError("dated-parameters-missing:" + day)
                param_records.append(dict(row))
                selected.append(parse(row))
            params[day] = tuple(selected)
        updates, changes, remaining = [], [], []
        factual_sources=request.get('complete_day_sources')
        if factual_sources:
            if '2026-09-01' not in days or conn.execute('SELECT 1 FROM sheet_vitrina_v1_ready_snapshots WHERE as_of_date=? LIMIT 1',('2026-09-01',)).fetchone():
                raise ValueError('factual-upgrade-requires-unpublished-outer-date-hole')
        for record in records:
            plan = json.loads(record["plan_json"])
            if not set(days).intersection(plan.get("date_columns", [])):
                continue
            # Explicit active bundle only; old bundles retain their own roster/history.
            if record["bundle_version"] != source["bundle_version"]:
                continue
            facts=project_complete_day(plan,sources=factual_sources,conn=conn,bundle_version=record['bundle_version'],operation_id=operation_id) if factual_sources else {'plan':plan,'changes':[]}
            if last_known:
                from packages.application.vitrina_last_known_projection import project_last_known
                result = project_last_known(plan, dates=days, source=source, parameters=params,
                                            operation_id=operation_id)
            elif proxy_only:
                result = {'plan': plan, 'changes': [], 'remaining': []}
                for day in days:
                    revised = recalculate_dated_proxy(result['plan'], day=day, parameters=params[day], operation_id=operation_id)
                    result['plan'] = revised['plan']
                    result['changes'].extend(revised['changes'])
                    result['remaining'].extend(revised['remaining'])
            else:
                result = project(facts['plan'], dates=days, source=source, parameters=params, operation_id=operation_id)
            result['changes']=facts['changes']+result['changes']
            if request.get('current_only'):
                # Current cost is an official management operand, not the
                # exceptional frozen historical cost projection.
                for change in result['changes']:
                    if change['row_id'] in source['costs']:
                        cell={**source['costs'][change['row_id']], 'operation_id':operation_id}
                        result['plan']['metadata']['server_cell_presentation'][change['row_id']][change['date']]=cell
                        change['provenance']=cell
            remaining.extend(result["remaining"])
            if result["changes"]:
                before_untouched = non_target_digest(plan, result['changes'])
                after_untouched = non_target_digest(result['plan'], result['changes'])
                if before_untouched != after_untouched:
                    raise ValueError('non-target-content-changed')
                after = json.dumps(result["plan"], ensure_ascii=False, separators=(",", ":"))
                updates.append({"bundle_version": record["bundle_version"], "as_of_date": record["as_of_date"],
                    "snapshot_id": record["snapshot_id"], "before_sha256": digest(record["plan_json"]), "after_plan_json": after,
                    "non_target_before": before_untouched, "non_target_after": after_untouched})
                changes.extend({**c, "snapshot_id": record["snapshot_id"], "outer_date": record["as_of_date"]} for c in result["changes"])
        extra = {}
        if 'ready_parent' in request:
            if (not last_known or len(days) != 1 or len(records) != 1 or len(updates) != 1
                    or days != [records[0]['as_of_date']] or any(c['date'] != days[0] for c in changes)):
                raise ValueError('scoped-estimate-not-single-ready')
            extra['scoped_inputs'] = dict(parent=scoped_parent(conn, request, records[0]),
                source_sha256=digest(source), request_sha256=digest(request))
        return {**extra, "updates": updates, "changes": changes, "remaining": remaining,
            "prestate_sha256": digest({"records": records, "parameters": param_records}),
            "before_images": [r for r in records if any(u["bundle_version"] == r["bundle_version"] and u["as_of_date"] == r["as_of_date"] for u in updates)],
            "source_sha256": digest(source), "operation_id": operation_id}

    def preview(self, request: dict[str, Any], operation_id: str) -> dict[str, Any]:
        runtime, db = self.target(request)
        backup = runtime / 'evidence' / (operation_id + '.before.json')
        if backup.exists():
            saved = json.loads(backup.read_text())
            if saved.get('request_sha256') is not None and saved['request_sha256']!=digest(request):
                raise ValueError('accounting-recovery-operation-request-changed')
            candidate = saved['candidate']
        else:
            with readonly(db) as conn:
                candidate = self.build(request, operation_id, conn)
        return {"operation_id": operation_id, "target": str(db),
            "scope": {"dates": request["dates"], "source_snapshot_id": request["source"]["snapshot_id"],
                "changed_cells": len(candidate["changes"]), "changed_snapshots": len(candidate["updates"])},
            "prestate_sha256": candidate["prestate_sha256"], "candidate_sha256": digest(candidate),
            "recovery": {"kind": "exact-ready-plan-before-images", "path": str(runtime / "evidence" / (operation_id + ".before.json"))},
            "candidate": candidate}

    def recovery_admission(self, request, runtime):
        if request.get('reconcile_recovered_accounting') is not True:return nullcontext()
        from packages.application.business_data_heavy_admission import heavy_admitted
        return heavy_admitted(runtime,operation='accounting_ready_reconcile')

    def recovery_book_lock(self, request, runtime):
        if request.get('reconcile_recovered_accounting') is not True:return nullcontext()
        from packages.application.fbs_accounting_runtime import writer_lock
        return writer_lock(runtime)

    def apply(self, request: dict[str, Any], operation_id: str, preview: dict[str, Any]) -> dict[str, Any]:
        if request.get('reconcile_recovered_accounting') is not True:
            return self._apply(request,operation_id,preview)
        try:
            return self._apply(request,operation_id,preview)
        except BaseException:
            runtime,_=self.target(request)
            if request.get('reconcile_recovered_accounting') is True and (runtime/'evidence'/(operation_id+'.before.json')).exists():
                from apps.production_apply_contract import AmbiguousSubmit
                raise AmbiguousSubmit('accounting-recovery-same-operation-readback-required') from None
            raise

    def _apply(self, request: dict[str, Any], operation_id: str, preview: dict[str, Any]) -> dict[str, Any]:
        runtime, db = self.target(request)
        with self.recovery_admission(request,runtime), warehouse_functional_job_lock(runtime, blocking=False), warehouse_sync_lock(runtime, blocking=False), self.recovery_book_lock(request,runtime):
            with sqlite3.connect(db, timeout=30) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN IMMEDIATE")
                self.target(request)
                candidate = self.build(request, operation_id, conn)
                if candidate["prestate_sha256"] != preview["prestate_sha256"] or digest(candidate) != preview["candidate_sha256"]:
                    raise ValueError("candidate-cas-drift")
                if not candidate["updates"]:
                    return {"operation_id": operation_id, "disposition": "no_change"}
                evidence = runtime / "evidence"
                evidence.mkdir(exist_ok=True)
                backup = evidence / (operation_id + ".before.json")
                before = {"operation_id": operation_id, "target": str(db), "runtime_sha": request["runtime_sha"],
                    "candidate_sha256": preview["candidate_sha256"], "candidate": candidate, "source": request["source"]}
                if request.get('reconcile_recovered_accounting') is True or 'scoped_inputs' in candidate:
                    before['request_sha256']=digest(request)
                if backup.exists():
                    raise ValueError("operation-already-attempted-use-readback")
                private_json(backup, before)
                if request.get('reconcile_recovered_accounting') is True:
                    directory=os.open(evidence,os.O_RDONLY)
                    try:os.fsync(directory)
                    finally:os.close(directory)
                if digest(json.loads(backup.read_text())) != digest(before):
                    raise ValueError("backup-verification-failed")
                for update in candidate["updates"]:
                    before_row = next(r for r in candidate["before_images"] if r["bundle_version"] == update["bundle_version"] and r["as_of_date"] == update["as_of_date"])
                    count = replace_ready(conn, expected=ExpectedReady(update["bundle_version"],update["as_of_date"],before_row["plan_json"],candidate.get('authority')), plan_json=update["after_plan_json"]).rowcount
                    if count != 1:
                        raise ValueError("snapshot-cas-failed")
                    if 'scoped_inputs' in candidate:
                        scoped_receipt(conn, expected=ExpectedReady(update['bundle_version'], update['as_of_date'], before_row['plan_json']),
                            after=update['after_plan_json'], operation=operation_id, kind='dated_cost_estimate',
                            inputs=candidate['scoped_inputs'])
                conn.commit()
        return {"operation_id": operation_id, "disposition": "submitted"}

    def readback(self, request: dict[str, Any], operation_id: str) -> dict[str, Any]:
        runtime, db = self.target(request)
        backup = runtime / "evidence" / (operation_id + ".before.json")
        if not backup.exists():
            return {"operation_id": operation_id, "state": "not_submitted"}
        saved=json.loads(backup.read_text())
        if saved.get('request_sha256') is not None and saved['request_sha256']!=digest(request):
            raise ValueError('accounting-recovery-operation-request-changed')
        candidate = saved['candidate']
        if candidate.get('mode') == 'closed_accounting_ready_reconciliation_v1':
            from packages.application.management_accounting_reconciliation import readback
            with readonly(db) as conn:
                return {**readback(conn,candidate,operation_id),'recovery_reference':str(backup)}
        exact, bad = 0, []
        with readonly(db) as conn:
            for update in candidate["updates"]:
                row = conn.execute("SELECT plan_json FROM sheet_vitrina_v1_ready_snapshots WHERE bundle_version=? AND as_of_date=?", (update["bundle_version"], update["as_of_date"])).fetchone()
                if row is None:
                    bad.append(update["as_of_date"])
                    continue
                if 'scoped_inputs' in candidate and (row[0] != update['after_plan_json'] or not scoped_confirmed(
                        conn, operation_id, 'dated_cost_estimate', candidate['scoped_inputs'], row[0])):
                    bad.append('scoped-receipt:' + update['as_of_date'])
                plan = json.loads(row[0]); sheet = data_sheet(plan)
                selected_changes = [c for c in candidate['changes'] if c['snapshot_id'] == update['snapshot_id']]
                if non_target_digest(plan, selected_changes) != update['non_target_before']:
                    bad.append('non-target-drift:' + update['as_of_date'])
                rows = {r[1]: r for r in sheet["rows"]}
                for change in candidate["changes"]:
                    if change["snapshot_id"] != update["snapshot_id"]:
                        continue
                    day, key = change["date"], change["row_id"]
                    cell = plan.get("metadata", {}).get("server_cell_presentation", {}).get(key, {}).get(day, {})
                    if (day not in sheet["header"] or key not in rows or rows[key][sheet["header"].index(day)] != change["after"]
                        or cell.get("operation_id") != operation_id or cell.get("management_value") != change["provenance"]["management_value"]):
                        bad.append(key + "@" + day)
                    else:
                        exact += 1
        return {"operation_id": operation_id, "state": "applied" if not bad else "ambiguous",
                "verified_cells": exact, "mismatches": bad, "recovery_reference": str(backup)}

    def rollback(self, request: dict[str, Any], operation_id: str) -> dict[str, Any]:
        """Exact before-image recovery; refuses any post-apply snapshot drift."""
        runtime, db = self.target(request)
        saved=json.loads((runtime / 'evidence' / (operation_id + '.before.json')).read_text())
        if saved.get('request_sha256') is not None and saved['request_sha256']!=digest(request):
            raise ValueError('accounting-recovery-operation-request-changed')
        candidate=saved['candidate']
        with self.recovery_admission(request,runtime), warehouse_functional_job_lock(runtime, blocking=False), warehouse_sync_lock(runtime, blocking=False), self.recovery_book_lock(request,runtime):
            with sqlite3.connect(db, timeout=30) as conn:
                conn.execute('BEGIN IMMEDIATE')
                self.target(request)
                if candidate.get('mode')=='closed_accounting_ready_reconciliation_v1':
                    from packages.application.management_accounting_reconciliation import readback
                    conn.row_factory=sqlite3.Row
                    if readback(conn,candidate,operation_id)['state']!='applied':raise ValueError('rollback-cas-drift')
                for update, before in zip(candidate['updates'], candidate['before_images']):
                    count = replace_ready(conn, expected=ExpectedReady(update['bundle_version'],update['as_of_date'],update['after_plan_json'],candidate.get('authority')), plan_json=before['plan_json']).rowcount
                    if count != 1: raise ValueError('rollback-cas-drift')
                    if 'scoped_inputs' in candidate:
                        scoped_undo(conn, operation_id, 'dated_cost_estimate', candidate['scoped_inputs'],
                                    update['after_plan_json'])
                conn.commit()
        return {'operation_id':operation_id, 'restored_snapshots':len(candidate['updates'])}


def main() -> None:
    from apps.production_apply_launcher import execute
    envelope = json.load(sys.stdin)
    receipt = execute(action=envelope.get("action", "preview"), adapter_name=envelope.get('adapter', "web_vitrina_management_history_v1"),
        operation_id=envelope["operation_id"], request=envelope["request"],
        expected_prestate=envelope.get("expected_prestate", ""), expected_candidate=envelope.get("expected_candidate", ""))
    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    from packages.procedure_journal import cli_scope

    with cli_scope("web_vitrina_management_history"):
        main()
