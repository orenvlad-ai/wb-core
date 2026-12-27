"""Private fixed FD worker, dormant. No user-facing command or admission bypass."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import os
import sys
import time

from packages.application.owned_history_worker_capability import (
    CONTRACT, CYCLE_PHASE_PROTOCOL, SUPPLIER_PHASE_PROTOCOL, HistoryDelegationError, child_bootstrap, file_digest, fingerprint,
    lock_proof, process_generation, read_json, receive_message, send_message, history_child_failure,
)


def _bound(cap):
    from packages.application.owned_history_worker import source_binding
    from packages.application.business_data_heavy_admission import current_heavy_owner
    from packages.application.business_data_procedure_admission import already_admitted
    runtime = Path(cap["runtime_dir"])
    root = Path(cap["candidate_root"])
    if (runtime != runtime.resolve() or root != root.resolve() or root.is_relative_to(runtime)
            or cap["parent_pid"] != os.getppid()
            or process_generation(cap["parent_pid"]) != cap["parent_generation"]
            or source_binding(runtime) != cap["source"]
            or file_digest(cap["runtime_contract"]) != cap["runtime_contract_digest"]
            or current_heavy_owner(runtime) is not None or already_admitted(runtime)):
        raise HistoryDelegationError("history_worker_binding_changed")
    for item in cap["locks"]:
        proof = item["proof"]
        if proof != lock_proof(item["fd"], proof["path"], mode=proof["mode"], parent_pid=cap["parent_pid"]):
            raise HistoryDelegationError("history_worker_lock_changed")
    job = cap["cycle_owner"]
    if cap.get("owner_kind") == "historical_receipt_completion":
        from packages.application.historical_receipt_completion import check_live_owner
        from packages.application.web_vitrina_snapshot_admission import api_jobs_admission
        check_live_owner(runtime, job, parent_pid=cap["parent_pid"])
        if api_jobs_admission(runtime) != "idle":
            raise HistoryDelegationError("history_worker_standalone_admission_changed")
    elif job is not None:
        if read_json(runtime / "finished-snapshot-api-jobs" / ("job-" + job["job_id"] + ".json"), limit=4096) != job:
            raise HistoryDelegationError("history_worker_job_changed")
    else:
        from packages.application.web_vitrina_snapshot_admission import api_jobs_admission
        if cap.get("owner_kind") != "history" or api_jobs_admission(runtime) != "idle":
            raise HistoryDelegationError("history_worker_standalone_admission_changed")


def _grant_phase(channel, cap, phase):
    error = "cycle_history_phase_unproven" if "cycle_phase_protocol" in cap else "supplier_history_phase_unproven"
    request = {"contract": CONTRACT, "invocation": cap["invocation"], "phase": phase}
    send_message(channel, request)
    grant = receive_message(channel, deadline=time.monotonic() + cap["inner_seconds"])
    if not isinstance(grant, dict):
        raise HistoryDelegationError(error)
    deadline = grant.get("inner_deadline")
    now = time.monotonic()
    if (grant != {**request, "inner_deadline": deadline} or type(deadline) not in (int, float)
            or not now < deadline <= now + cap["inner_seconds"]):
        raise HistoryDelegationError(error)
    return deadline


def settle_published_checkpoint(store, base, deadline):
    """An earlier worker may have died between CURRENT and unlink(PENDING).

    Portion only, never capture/verify. A checkpoint of another operation
    must not become the baseline of this one. Keep ambiguous evidence intact.
    """
    from packages.application.owned_history_native_ack import _object
    from packages.application.web_vitrina_history_compiler import digest
    path = store.root / "PENDING.json"
    if not base or not path.exists():
        return
    with store._writer():
        pointer = store._current()
        if not pointer or pointer["current"] != base:
            raise HistoryDelegationError("history_worker_base_changed")
        pending = read_json(path)
        if pending.get("base") == base:
            return  # Active partial work. The normal baseline verifies it.
        edition = store.edition(base)
        invalid = "history_stale_pending_metadata_invalid"
        if (pending.get("rolling14") is not True or "base" not in pending
                or pending["base"] != pointer.get("previous")
                or pending.get("catalog") != edition["catalog"]
                or pending.get("refs") != edition["days"]
                or pending.get("day_catalogs") != store.day_catalogs(edition)
                or pending.get("day_proofs") != store.day_proofs(edition)):
            raise HistoryDelegationError(invalid)
        vector = pending["vector"]
        if (len(vector["dates"]) > store.max_days or
                any(vector[k] != edition["consumed"][k] for k in ("coverage", "epoch"))):
            raise HistoryDelegationError(invalid)
        today = edition["rolling14"]["business_date"]
        window = store.rolling_scope(vector, today)
        matching = {day for day, token in vector["dates"].items()
                    if pending["day_proofs"].get(day) == {"epoch": vector["epoch"], "token": token}}
        if not window or not window <= matching:
            raise HistoryDelegationError(invalid)
        # A contiguous native read may contain unrelated archive days with
        # coincident tokens. Only the original target digest authorizes scope.
        hint = store.root / 'PENDING.scope.json'
        candidates = [window]
        if hint.exists():
            prior = read_json(hint, limit=16384)
            if prior.get('target') == pending.get('target'):
                dates = set(prior['scope_dates'])
                if window <= dates <= matching:
                    candidates.append(dates)
        # Pre-upgrade checkpoints have no scope hint. Try the actual dirty
        # dates and the lower bound of the former cycle read, then full match.
        previous = store.edition(pending['base']) if pending['base'] else None
        old = store.day_proofs(previous) if previous else {}
        dirty = {day for day in matching if old.get(day) != pending['day_proofs'][day]}
        candidates.extend([window | dirty, matching])
        first = min(vector['dates'])
        if first in matching and first not in window:
            candidates.append(window | {first})
            candidates.extend(window | {first, day} for day in matching - window)
        scope = next((days for days in candidates
                      if digest([vector, edition["catalog"], sorted(days)]) == pending.get("target")), None)
        if not scope:
            raise HistoryDelegationError(invalid)
        store.read_catalog(edition["catalog"])
        for day in scope:
            _object(store, day, edition["days"][day], pending["day_catalogs"][day], deadline)
        if store._current() != pointer or read_json(path) != pending:
            raise HistoryDelegationError("history_readback_changed_during_verify")
        path.unlink()


def execute(cap, channel=None):
    # Bootstrap has authenticated inherited kernel capability before these
    # imports/constructors. No ContextVar lease or source producer is installed.
    from packages.business_time import current_business_date_iso
    from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
    from packages.application.storage_registry import StoreRegistry
    from packages.application.web_vitrina_history_live_adapter import LiveNativeAdapter, capture_initial_proofs, update_live_history
    from packages.application.web_vitrina_history_store import HistoryStore, _atomic
    from packages.application.web_vitrina_history_compiler import digest, dates_between
    from packages.application.owned_history_native_ack import verified_derived_state, source_stamp, stamp_after_derived_read
    _bound(cap)
    contract = read_json(cap["runtime_contract"], limit=1024 * 1024)
    repo = Path(__file__).resolve().parents[1]
    for relative, expected in contract["formula_code_hashes"].items():
        path = repo / relative
        if path.resolve() != path or not path.is_relative_to(repo) or file_digest(path) != expected:
            raise HistoryDelegationError("history_worker_formula_code_changed")
    if (contract["candidate_root"] != cap["candidate_root"] or contract["formula_epoch"] != cap["formula_epoch"]
            or not 0 < cap["inner_seconds"] <= 240 or not 1 <= cap["max_recomputes"] <= 31):
        raise HistoryDelegationError("history_worker_contract_changed")
    now = datetime.fromisoformat(cap["now"])
    if now.tzinfo is None:
        raise HistoryDelegationError("history_worker_clock_invalid")
    today = current_business_date_iso(now)
    first = (datetime.fromisoformat(today) - timedelta(days=13)).date().isoformat()
    root, runtime_dir = Path(cap["candidate_root"]), Path(cap["runtime_dir"])
    runtime = RegistryUploadDbBackedRuntime(runtime_dir, store_registry=StoreRegistry(runtime_dir))
    anchor = cap["anchor"]
    source_dates = cap.get("source_dates") or dates_between(first, today)
    backfill_dates = cap.get("backfill_dates") or []
    if (not isinstance(source_dates, list) or source_dates != sorted(set(source_dates)) or not source_dates
            or len(source_dates) > 366 or any(datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day or day > today for day in source_dates)
            or not set(backfill_dates) <= set(source_dates)):
        raise HistoryDelegationError("history_worker_date_scope_invalid")
    scope_dates = sorted({day for day in source_dates if first <= day <= today} | set(backfill_dates))
    if sum(cap.get(key) is not None for key in ("historical_receipt", "policy_receipt", "supplier_receipt")) > 1:
        raise HistoryDelegationError("history_multiple_source_authorities")
    historical=None
    if cap.get('historical_receipt') is not None:
        from packages.application.fbs_accounting_historical_history import HistoricalReceipt
        binding=cap['historical_receipt']
        historical=HistoricalReceipt(runtime,binding['operation_id'],binding['attempt_id']).freeze_scope(now)
        if cap.get('owner_kind') not in {'cycle','historical_receipt_completion'} or historical.binding()!=binding:
            raise HistoryDelegationError('historical_history_worker_binding_changed')
        historical.validate_sources_readonly(now=now)
        old_dates={day for day in binding['dates'] if day < (datetime.fromisoformat(today)-timedelta(days=1)).date().isoformat()}
        closed_dates=set((cap.get('closed_receipt') or {}).get('dates',[]))
        if backfill_dates!=sorted(old_dates|closed_dates) or len(closed_dates)>2:
            raise HistoryDelegationError('historical_history_worker_scope_changed')
    policy=None
    if cap.get('policy_receipt') is not None:
        from packages.application.operator_policy_history import PolicyHistory
        binding=cap['policy_receipt'];policy=PolicyHistory(runtime,binding['operation_id'],binding['attempt_id'])
        if cap.get('owner_kind')!='cycle' or policy.binding()!=binding:
            raise HistoryDelegationError('policy_history_worker_binding_changed')
        policy.validate_sources_readonly(now=now)
        selected={d for d in binding['dates'] if d<(datetime.fromisoformat(today)-timedelta(days=1)).date().isoformat()}
        closed_dates=set((cap.get('closed_receipt') or {}).get('dates',[]))
        if backfill_dates!=sorted(selected|closed_dates) or len(closed_dates)>2:
            raise HistoryDelegationError('policy_history_worker_scope_changed')
    supplier=None
    if cap.get('supplier_receipt') is not None:
        from packages.application.operator_supplier_history import SupplierHistory
        binding=cap['supplier_receipt'];supplier=SupplierHistory(runtime,binding['operation_id'],binding['attempt_id'])
        if cap.get('owner_kind')!='cycle' or supplier.binding()!=binding:
            raise HistoryDelegationError('supplier_history_worker_binding_changed')
        supplier.validate_sources_readonly(now=now)
        selected={d for d in binding['dates'] if d<(datetime.fromisoformat(today)-timedelta(days=1)).date().isoformat()}
        closed_dates=set((cap.get('closed_receipt') or {}).get('dates',[]))
        if backfill_dates!=sorted(selected|closed_dates) or len(closed_dates)>2:
            raise HistoryDelegationError('supplier_history_worker_scope_changed')
    if cap.get("owner_kind", "cycle") in {"cycle","historical_receipt_completion"} and ((historical is None and policy is None and supplier is None and len(backfill_dates) > 2)
            or source_dates != dates_between(min((first, *backfill_dates)), today)):
        raise HistoryDelegationError("history_worker_cycle_date_scope_invalid")

    if cap.get("owner_kind", "cycle") == "cycle" and historical is None and policy is None and supplier is None:
        if backfill_dates != sorted((cap.get("closed_receipt") or {}).get("dates", [])):
            raise HistoryDelegationError("history_closed_exact_scope_changed")

    phased = "supplier_phase_protocol" in cap
    if phased and (cap["supplier_phase_protocol"] != SUPPLIER_PHASE_PROTOCOL or channel is None or supplier is None):
        raise HistoryDelegationError("supplier_history_phase_unproven")
    cycle_phased = "cycle_phase_protocol" in cap
    if cycle_phased and (cap["cycle_phase_protocol"] != CYCLE_PHASE_PROTOCOL or channel is None
            or cap.get("owner_kind") != "cycle" or cap["mode"] != "portion" or phased
            or any(x is not None for x in (supplier, historical, policy))):
        raise HistoryDelegationError("cycle_history_phase_unproven")
    work_until = _grant_phase(channel, cap, "derived_work") if phased else None

    class AnchoredAdapter(LiveNativeAdapter):
        def capture(self):
            _bound(cap)
            vector = super().capture()
            if anchor is not None and (vector != anchor["vector"] or self.fence != anchor["fence"]):
                from packages.application.owned_history_mismatch_diagnostics import anchor_mismatch
                try:
                    mismatch = anchor_mismatch(anchor, vector, self.fence, self.capture_diagnostics)
                except Exception:
                    mismatch = None  # Explanations never replace the original refusal.
                raise HistoryDelegationError("history_worker_anchor_changed", mismatch=mismatch)
            return vector

    adapter = AnchoredAdapter(db_path=runtime.db_path, runtime_dir=runtime_dir,
        cache_dir=root / "proofs", now=now, date_from=source_dates[0], date_to=source_dates[-1], formula_epoch=cap["formula_epoch"],
        historical_receipt=historical)
    # Canonical contiguous source context. Only rolling_scope may be written;
    # intervening archive dates are read without enrollment or re-evaluation.
    store = HistoryStore(root / "history")
    deadline = work_until if phased else time.monotonic() + cap["inner_seconds"]
    if cap["mode"] == "capture":
        if anchor is not None:
            raise HistoryDelegationError("history_capture_must_not_accept_anchor")
        vector, _ = capture_initial_proofs(adapter, deadline)
        pointer = store._current()
        old = store.edition() if pointer else None
        catalog = store.day_catalogs(old)[max(old["days"])] if old and old["days"] else None
        from packages.application.vitrina_daily_sales_history import needs_refresh
        # A native write already includes the diagnostic. Check a possible
        # sales-only change only when the worker could otherwise exit early.
        clean = old and not store.rolling_status(vector, today, backfill_dates)["dirty_dates"]
        value = {"now": cap["now"], "window_from": first, "window_to": today,
                 "refresh_daily_sales": bool(clean and needs_refresh(store, old, runtime, now)),
                 "vector": vector, "fence": adapter.fence, "capture_diagnostics": adapter.capture_diagnostics, "base": pointer["current"] if pointer else None,
                 "existing_catalog": catalog, "catalog_context": digest({**adapter.context, "group_blocks": True}),
                 "source": cap["source"], "runtime_contract_digest": cap["runtime_contract_digest"],
                 "formula_epoch": cap["formula_epoch"], "source_dates": source_dates,
                 "scope_dates": scope_dates, "backfill_dates": backfill_dates}
        if cap.get("day_operation") and cap["owner_kind"] == "cycle":
            value["day_operation"] = cap["day_operation"]
        _bound(cap)
        return {"status": "captured", "anchor": value}
    if (not isinstance(anchor, dict) or anchor["now"] != cap["now"]
            or anchor["window_from"] != first or anchor["window_to"] != today
            or anchor["source"] != cap["source"] or anchor["runtime_contract_digest"] != cap["runtime_contract_digest"]
            or anchor["formula_epoch"] != cap["formula_epoch"] or anchor["source_dates"] != source_dates
            or anchor["scope_dates"] != scope_dates or anchor["backfill_dates"] != backfill_dates):
        raise HistoryDelegationError("history_portion_anchor_binding_mismatch")

    if cap["mode"] == "verify":
        from packages.application.owned_history_source_watch import HistorySourceWatch
        with closing(HistorySourceWatch(runtime_dir, runtime.db_path, inherited=cap.get("source_watch_fd"))) as watch:
            directories = watch.arm()
            stamp = source_stamp(runtime_dir, runtime.db_path)
            adapter.capture()  # Fresh bounded fence; no compiler/publication retry.
            observed = verified_derived_state(store, anchor, cap.get("target"), deadline)
            if observed["terminal"] and store.start_dates_changed(store.edition(), contract.get("metric_start_dates", {})):
                observed["terminal"] = False
            # Immutable object hashing does not consume the operational DB. Fence
            # native receipt reads and the final anchored capture with a fresh full
            # stamp, retaining generation/book/policy guards over the whole verify.
            watch.check(allow_operational_writes=True)
            watch.watch_current_files()  # The operational WAL may have rotated during the relaxed interval.
            stamp = stamp_after_derived_read(runtime_dir, runtime.db_path, stamp)
            if observed["terminal"] and cap.get("closed_receipt") is not None:
                from types import SimpleNamespace
                from packages.application.sheet_vitrina_v1_closed_backlog import ClosedBacklog
                closed = ClosedBacklog(SimpleNamespace(block=SimpleNamespace(runtime=runtime)))
                value = closed.status()
                binding = cap["closed_receipt"]
                from packages.application.owned_history_native_ack import closed_receipt_digest
                if closed_receipt_digest(value) != binding["digest"] or not set(binding["dates"]) <= set(backfill_dates):
                    raise HistoryDelegationError("history_closed_receipt_changed")
                canonical_adapter = LiveNativeAdapter(db_path=runtime.db_path, runtime_dir=runtime_dir,
                    cache_dir=root / "proofs", now=now, date_from=source_dates[0], date_to=source_dates[-1],
                    formula_epoch=cap["formula_epoch"], historical_receipt=historical)
                native = closed.validate_native_readonly(value=value, adapter=canonical_adapter, store=store,
                    backfill_dates=tuple(binding["dates"]))
                if (native["vector"] != anchor["vector"] or native["fence"] != anchor["fence"]
                        or native["current"] != observed["current"]):
                    raise HistoryDelegationError("history_closed_native_anchor_changed")
                observed["closed"] = {key: native[key] for key in ("receipt_digest", "native")}
            if observed['terminal'] and historical is not None:
                canonical_adapter=LiveNativeAdapter(db_path=runtime.db_path,runtime_dir=runtime_dir,cache_dir=root/'proofs',
                    now=now,date_from=source_dates[0],date_to=source_dates[-1],formula_epoch=cap['formula_epoch'],
                    historical_receipt=historical)
                native=historical.validate_native_readonly(adapter=canonical_adapter,store=store,now=now)
                if native['vector']!=anchor['vector'] or native['fence']!=anchor['fence'] or native['current']!=observed['current']:
                    raise HistoryDelegationError('historical_history_native_anchor_changed')
                observed['historical']={key:native[key] for key in ('receipt_digest','native')}
            if observed['terminal'] and policy is not None:
                canonical_adapter=LiveNativeAdapter(db_path=runtime.db_path,runtime_dir=runtime_dir,cache_dir=root/'proofs',
                    now=now,date_from=source_dates[0],date_to=source_dates[-1],formula_epoch=cap['formula_epoch'])
                native=policy.validate_native_readonly(adapter=canonical_adapter,store=store,now=now)
                if native['vector']!=anchor['vector'] or native['fence']!=anchor['fence'] or native['current']!=observed['current']:
                    raise HistoryDelegationError('policy_history_native_anchor_changed')
                observed['policy']={key:native[key] for key in ('receipt_digest','native')}
            if observed['terminal'] and supplier is not None:
                if phased:
                    deadline = _grant_phase(channel, cap, "supplier_native_proof")
                canonical_adapter=LiveNativeAdapter(db_path=runtime.db_path,runtime_dir=runtime_dir,cache_dir=root/'proofs',
                    now=now,date_from=source_dates[0],date_to=source_dates[-1],formula_epoch=cap['formula_epoch'])
                native=supplier.validate_native_readonly(adapter=canonical_adapter,store=store,now=now)
                if native['vector']!=anchor['vector'] or native['fence']!=anchor['fence'] or native['current']!=observed['current']:
                    raise HistoryDelegationError('supplier_history_native_anchor_changed')
                observed['supplier']={key:native[key] for key in ('receipt_digest','native')}
            if observed['terminal'] and cap.get('owner_kind') == 'cycle':
                # Capture within the same strict watch as the terminal
                # native fence. Its digest still covers both counters.
                from packages.application.day_publication_readback import catalog_revisions
                from packages.application.ready_publication import readonly, canonical
                with readonly(runtime.db_path) as conn:
                    observed['day_catalog_revisions'] = canonical(catalog_revisions(conn))
            if adapter.capture() != anchor["vector"] or store._current() != observed["current"]:
                raise HistoryDelegationError("history_readback_changed_during_verify")
            _bound(cap)
            watch.verify_final_stamp(stamp, source_stamp(runtime_dir, runtime.db_path))
            if phased and time.monotonic() >= deadline:
                raise HistoryDelegationError("history_dated_readback_deadline")
            return {"status": "verified", "watch_directories": directories, "invocation": cap["invocation"], "source_stamp": stamp, **observed}

    def check_base():
        pointer = store._current()
        if (pointer["current"] if pointer else None) != anchor["base"]:
            raise HistoryDelegationError("history_worker_base_changed")
        old = store.edition() if pointer else None
        catalog = store.day_catalogs(old)[max(old["days"])] if old and old["days"] else None
        if catalog != anchor["existing_catalog"]:
            raise HistoryDelegationError("history_worker_base_catalog_changed")

    class AnchoredStore(HistoryStore):
        def _commit_rolling(self, edition, current_id, deadline_monotonic, approval, writer_fd):
            from packages.application.day_publication_protection import check_history
            from packages.application.day_publication_readback import bind_history_operation
            check_history(runtime, self, edition, current_id, deadline_monotonic or deadline)
            bind_history_operation(runtime, self, edition, current_id, anchor)
            return super()._commit_rolling(edition, current_id, deadline_monotonic, approval, writer_fd)

        def update(self, **args):
            nonlocal deadline
            check_base()
            catalog = args["catalog"]
            if catalog["context_epoch"] != anchor["catalog_context"] or args["vector"] != anchor["vector"]:
                raise HistoryDelegationError("history_worker_catalog_context_changed")
            old = self.edition() if anchor["base"] else None
            merged = self._merged_catalog(old["catalog"] if old else None, catalog, args.get("metric_start_dates"))
            proof = {"contract": CONTRACT, "invocation": cap["invocation"], "anchor_digest": fingerprint(anchor),
                     "base": anchor["base"], "fresh_catalog": digest(catalog), "merged_catalog": digest(merged),
                     "target": digest([anchor["vector"], digest(merged), scope_dates])}
            if cap.get("target") is not None and any(proof[key] != cap["target"][key]
                    for key in ("fresh_catalog", "merged_catalog", "target")):
                raise HistoryDelegationError("history_worker_target_changed")
            # Read durable pre-existing progress before any pending mutation.
            # Reused old checkpoints cannot masquerade as newly completed days.
            proof["baseline_completed"] = verified_derived_state(store, anchor, proof, deadline,
                first_baseline=cap.get("target") is None)["completed"]
            intent = root / "proofs" / ("owned-portion-" + cap["invocation"] + ".json")
            if intent.exists():
                raise HistoryDelegationError("history_worker_invocation_already_submitted")
            if phased:
                # The native catalog and exact point of continuation are known.
                # Use the remaining invocation allowance for durable dated work.
                deadline = _grant_phase(channel, cap, "dated_write")
                _bound(cap)
                check_base()
                adapter.deadline = deadline
                args["deadline_monotonic"] = deadline
            _atomic(intent, proof)  # Exact dated target before writer mutation.
            if backfill_dates:
                # A bounded hint for this target only. Neither progress nor
                # an authorization: the digest in PENDING must independently match.
                # A first publication with closed dates has no directory yet.
                # Let the store create it and check the anchor under its own lock.
                with self._writer():
                    check_base()
                    _atomic(self.root / 'PENDING.scope.json',
                            dict(target=proof['target'], scope_dates=scope_dates))
            from packages.application.day_publication_protection import preserve_history
            compile_day = args['compile_day']
            args['compile_day'] = lambda day: preserve_history(runtime, compile_day(day),
                store=self, old=old, business_day=args['business_date'], deadline=deadline)
            return super().update(**args)

    check_base()
    if cap.get("target") is None:
        settle_published_checkpoint(store, anchor["base"], deadline)
    def begin_phase(name):
        nonlocal deadline
        if time.monotonic() >= deadline:
            raise HistoryDelegationError("history_dated_readback_deadline")
        deadline = _grant_phase(channel, cap, name)
        _bound(cap)
        check_base()
        return deadline

    result = update_live_history(adapter=adapter, runtime=runtime, store=AnchoredStore(store.root),
        begin_phase=begin_phase if cycle_phased else None,
        max_recomputes=cap["max_recomputes"], deadline_monotonic=deadline, rolling14=True,
        metric_start_dates=contract.get("metric_start_dates", {}), group_blocks=True, backfill_dates=backfill_dates)
    _bound(cap)
    if result.get("status") in {"published", "unchanged"}:
        edition = store.edition(result["edition_id"])
        proofs = store.day_proofs(edition)
        if (store._current()["current"] != result["edition_id"] or adapter.capture() != anchor["vector"]
                or any(proofs.get(day) != {"epoch": anchor["vector"]["epoch"], "token": token}
                       for day, token in anchor["vector"]["dates"].items() if day in scope_dates)
                or store.rolling_status(anchor["vector"], today, backfill_dates)["dirty_dates"]):
            raise HistoryDelegationError("history_worker_terminal_proof_changed")
    return {key: result[key] for key in ("status", "edition_id", "recomputes", "completed", "total") if key in result}


def main():
    channel = None
    try:
        # Only an inherited endpoint index is accepted; argv never authorizes.
        if len(sys.argv) != 2:
            return 2
        channel, cap = child_bootstrap(int(sys.argv[1]))
        try:
            from packages.procedure_journal import child_scope
            with child_scope(cap.get("journal_parent"), cap["mode"], cap["invocation"]):
                try:
                    from packages.application.vitrina_daily_sales import publication_scope
                    with publication_scope(cap.get("daily_sales_admission")):
                        result = execute(cap, channel=channel)
                finally:
                    import resource
                    from packages.procedure_journal import event
                    event("history_worker", "resources", "sample",
                          rss_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        except Exception as exc:
            from packages.application.web_vitrina_history_store import HistoryUnavailable
            result = history_child_failure(exc, mode=cap["mode"], source_error=isinstance(exc, HistoryUnavailable))
        send_message(channel, {"contract": CONTRACT, "invocation": cap["invocation"], "result": result})
        return 0
    except Exception:
        return 2
    finally:
        if channel is not None:
            channel.close()


if __name__ == "__main__":
    raise SystemExit(main())
