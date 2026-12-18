"""WB bot evidence. Only the admitted operation records facts; GET never starts a reader."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

from packages.business_time import business_date_from_timestamp
from packages.application.sheet_vitrina_v1_authenticated_buyer import (
    WALLET_PRICE_METRIC_KEY, EFFECTIVE_DISCOUNT_METRIC_KEY, published_buyer_rows,
)

SELLER = {"seller_funnel_snapshot": "Воронка", "web_source_snapshot": "Поисковые запросы",
          "promo_by_price": "Акции"}
LABELS = {"seller": "Продавец", "buyer": "Покупатель"}
HUMAN = frozenset({"login_required", "two_factor_required", "security_challenge", "wrong_org"})
BUYER_LOGIN_REASONS = HUMAN | {"human_confirmation_required", "buyer_human_login_required",
    "buyer_two_factor_required", "buyer_security_challenge"}
BUYER_REASONS = BUYER_LOGIN_REASONS | {"session_unavailable", "context_changed", "operator_busy", "complete",
    "budget_exhausted", "eligible_roster_unknown", "cycle_slot_expired", "buyer_generation_unconfirmed",
    "attempt_limit", "human_confirmation_required", "buyer_reader_no_progress", "price_unavailable",
    "authenticated_price_unavailable", "authenticated_price_probe_failed", "buyer_reader_failed",
    "timeout", "rate_limited", "unavailable", "buyer_source_failure", "outside_measurement_window", "measurement_deadline"}
VERIFIED = ContextVar("wb_verified_ready", default=None)
PROBE = ContextVar("seller_probe", default=None)


@contextmanager
def capture_seller(receipt, now, root=None):
    token = PROBE.set((receipt, now, root))
    try:
        yield
    finally:
        PROBE.reset(token)


def _decision(access):
    # Only explicit access evidence can create a bell item. The projection coalesces
    # subsequent steps with the open incident, irrespective of the collection result.
    return "login_required" if access in HUMAN else "no_login_request"


def seller_evidence(access, *, retry=False, generation="", checked=""):
    context = PROBE.get()
    if context is None:
        return
    receipt, now, root = context
    row = receipt.setdefault("wb_bots", {}).setdefault("seller", {})
    at = checked or now().isoformat()
    if root:
        from packages.application.wb_login import observe
        observe(root, "seller", access, at, generation, "source")
    row.update(access=access, checked_at=at, notification_policy=_decision(access))
    checks = row.setdefault("checks", [])
    checks.append(dict(at=at, result=access, retry_scheduled=retry))
    if retry:
        row["retried"] = True


def buyer_evidence(result):
    reason = result.get("reason") or ""
    step = (result.get("operator_attention") or {}).get("reason") or reason
    day = result.get("business_date", "")
    expected = set(result.get("expected_nm_ids") or [])
    reported = set(result.get("observed_nm_ids") or []) & expected
    verified = result.get("session_checked_at") or ""
    rows = result.get("item_states") or []
    started = _time(result.get("started_at"))
    finished = _time(result.get("finished_at"))

    def current(value):
        instant = _time(value)
        return instant > 0 and started <= instant and (not finished or instant <= finished)

    if not current(verified):
        verified = ""
    items = [r for r in rows if r["nm_id"] in reported and r.get("state") == "observed"
             and r.get("run_id") and current(r.get("last_observation_at"))
             and business_date_from_timestamp(r["last_observation_at"]) == day]
    observed = {r["nm_id"] for r in items}
    missing = expected - observed
    last = max((r["last_observation_at"] for r in items), key=_time, default="")
    access = (step if step in HUMAN else "unknown" if reason in {"session_unavailable", "context_changed"}
              else "valid" if _time(verified) else "unknown")
    # A later login request can stop the remaining queue. It cannot erase a
    # failed card attempt already recorded for another SKU in the same batch.
    failed_cards = [r for r in rows if r.get("nm_id") in missing and current(r.get("attempted_at"))
                    and r.get("reason") not in BUYER_LOGIN_REASONS]
    failure = max(failed_cards, key=lambda r: _time(r["attempted_at"]), default={})
    unavailable = result.get("status") == "unavailable"
    waiting = not failed_cards and (reason == "operator_busy" or step in HUMAN)
    status = ("waiting" if waiting and not observed else "failed" if unavailable
              else "unknown" if not expected else "success" if not missing else "partial" if observed else "failed")
    if unavailable and reason.startswith("buyer_source_"):
        reason = "buyer_source_failure"
    failures = result.get("session_probe_failures") or 0
    checked = verified if access == "valid" else result.get("finished_at", "")
    if access in HUMAN:
        checked = result.get("session_requested_at", checked)
    return dict(access=access, checked_at=checked,
                verified_at=verified, retried=bool(failures), probe_failures=failures, result=status,
                notification_policy=_decision(access),
                tasks=[dict(source="buyer", name="Цены", date=day, result=status,
                            covered=len(observed) if expected else None, expected=len(expected) or None,
                            attempt_count=max(int(unavailable), len(result.get("run_ids") or [])),
                            attempted_at=failure.get("attempted_at") or result.get("finished_at", ""),
                            failed_count=len(failed_cards),
                            failure_reason=(failure["reason"] if failure.get("reason") in BUYER_REASONS
                                            else "unknown" if failure else ""),
                            missing=sorted(missing)[:25], last_success=last, reason=reason if reason in BUYER_REASONS else "unknown")],
                next_retry_at=result.get("next_retry_at", ""), last_success=last)


def retry_metadata(note):
    """Copy only counters and validated times. Never store the free-form WB response."""
    fields = {}
    for key, value in re.findall(r"(?:^|;)\s*(attempt_count|last_attempt_at|next_retry_at)=([^;]+)", note or ""):
        if key == "attempt_count":
            if re.fullmatch(r"[0-9]{1,6}", value):
                fields[key] = int(value)
        elif _time(value):
            fields[key] = datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    return fields


def seller_results(slots):
    from packages.application.sheet_vitrina_v1_cycle import CAPTURE_UNAVAILABLE_KINDS
    rows = []
    for slot in slots:
        source = slot["source_key"]
        if source not in SELLER or slot["policy"] == "temporal_role_unavailable":
            continue
        origin = slot.get("origin")
        accepted = slot["policy"] in {"accepted_complete", "accepted_partial"}
        fresh = accepted and origin == "upstream_fetch" and slot.get("covered_count") != 0 and _time(slot.get("read_at"))
        kind = slot.get("latest_attempt_kind") or slot.get("kind")
        state = ("partial" if slot["policy"] == "accepted_partial" else "success") if fresh else (
            "retained" if accepted or slot["policy"] == "accepted_retained" else "failed")
        rows.append(dict(source=source, name=SELLER[source], date=slot["date"], result=state,
                         role=slot["temporal_slot"], covered=slot.get("covered_count") if fresh else None,
                         expected=slot.get("requested_count"), missing=slot.get("missing_ids", []),
                         reason=kind if kind in CAPTURE_UNAVAILABLE_KINDS or kind == "success" else "unknown",
                         notification_policy="collection_only",
                         attempt_count=slot.get("attempt_count", int(origin == "upstream_fetch")),
                         attempted_at=slot.get("last_attempt_at") or slot.get("read_at") or "",
                         next_retry_at=slot.get("next_retry_at", ""),
                         last_success=slot.get("read_at", "") if fresh else ""))
    fresh = [r for r in rows if r["last_success"]]
    failed = any(r["result"] in {"failed", "partial"} or
                 (r["result"] == "retained" and r["reason"] in CAPTURE_UNAVAILABLE_KINDS) for r in rows)
    state = ("partial" if fresh and failed else "failed" if failed else "success" if fresh
             else "retained" if rows else "unknown")
    return dict(result=state, tasks=rows, last_success=max((r["last_success"] for r in fresh), key=_time, default=""))


@contextmanager
def publication_scope():
    verified = []
    token = VERIFIED.set(verified)
    try:
        yield verified
    finally:
        VERIFIED.reset(token)


def confirm_publication(snapshot):
    current = VERIFIED.get()
    if current is not None:
        current.append(snapshot)


def _folder(runtime):
    return Path(runtime.runtime_dir) / "wb-bot-evidence"


def _save(runtime, name, data):
    from packages.application.web_vitrina_snapshot_admission import _atomic
    directory = _folder(runtime)
    try:
        directory.mkdir(exist_ok=True, mode=0o700)
        _atomic(directory / name, data)
        return True
    except OSError:
        return False


def save_access(runtime, key, access, checked):
    """One immutable, non-sensitive fact per explicit manual check (never on a status GET)."""
    if not getattr(runtime, "runtime_dir", None) or not _time(checked):
        return
    data = dict(manual=True, slot=checked, cycle="", bots={
        key: {"access": access, "checked_at": checked, "notification_policy": _decision(access)}})
    identity = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return _save(runtime, "check-" + identity + ".json", data)


def _document_digest(document):
    return sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _obligations(stage, roster, day):
    # This is dated, diagnostic policy only. Never alter closure or the measurement queue.
    evidence = stage.get("priority_evidence") or {}
    states = (evidence.get("shadow_obligation") or {}) if evidence.get("business_date") == day else {}
    required, unknown = [], []
    for nm in roster:
        state = (states.get(str(nm)) or states.get(nm) or {}).get("state")
        if state == "required":
            required.append(nm)
        elif state != "not_required":
            unknown.append(nm)
    return dict(required=required, unknown=unknown)


def published_proof(snapshot, stage, *, day, version):
    """The denominator is the frozen measurement queue, never a display row or priority."""
    roster = sorted(set(stage.get("expected_nm_ids") or []))
    profile = stage.get("profile_reference")
    if (not stage.get("eligible_roster_known") or not roster or not profile or not version
            or stage.get("business_date") != day or getattr(snapshot, "snapshot_id", "") != version
            or max(getattr(snapshot, "date_columns", []) or [""]) != day):
        return {}
    projection = published_buyer_rows(snapshot, roster)
    cells = snapshot.metadata.get("server_cell_presentation", {})
    proof = dict(date=day, profile=sha256(profile.encode()).hexdigest(), version=version,
                 roster=roster, wallet={}, discount={}, obligations=_obligations(stage, roster, day))
    for nm, values in projection.items():
        for label, key in (("wallet", WALLET_PRICE_METRIC_KEY), ("discount", EFFECTIVE_DISCOUNT_METRIC_KEY)):
            if values.get(key) is None:
                continue
            cell = cells[f"SKU:{nm}|{key}"][day]
            meta = cell.get("source_provenance") or {}
            if meta.get("profile_reference") != profile:
                continue
            facts = cell.get("metric_observations") or meta.get("metric_observations")
            proof[label][str(nm)] = [facts[0]["observation_reference"], values[key + "__observed_at"], values[key]]
    return proof


def _attach(runtime, receipt, key, proof):
    if not proof:
        return
    digest = _document_digest(proof)
    if _save(runtime, "proof-" + digest + ".json", proof):
        receipt[key] = {"date": proof["date"], "proof": digest}
    else:
        receipt[key] = {"date": proof["date"], "error": "evidence_storage_unavailable"}


def record_received(runtime, receipt, stage):
    """Persist the actual queue observations before warehouse, projection or publication."""
    day = receipt["business_date"]
    profile = stage.get("profile_reference")
    roster = sorted(set(stage.get("expected_nm_ids") or []))
    if (not profile or not stage.get("auth_run_reference") or not stage.get("eligible_roster_known")
            or stage.get("business_date") != day or not roster):
        return
    proof = dict(date=day, profile=sha256(profile.encode()).hexdigest(), roster=roster, wallet={}, discount={}, obligations=_obligations(stage, roster, day))
    observed = set(stage.get("observed_nm_ids") or []) & set(roster)
    for item in stage.get("item_states", []):
        nm = item["nm_id"]
        at = item.get("last_observation_at")
        if (nm not in observed or item.get("state") != "observed" or not item.get("run_id")
                or not _time(at) or business_date_from_timestamp(at) != day):
            continue
        reference = [f"{item['run_id']}:{nm}", at]
        proof["wallet"][str(nm)] = reference
        if item.get("discount_reason") == "":
            proof["discount"][str(nm)] = reference
    _attach(runtime, receipt, "wb_received", proof)


def record_published(runtime, receipt, snapshot, stage, ready):
    # A logical snapshot_id is reused throughout the day. Keep the verified CAS
    # fingerprint and receipt operation, so distinct publications never alias.
    if not ready.get("ready_fingerprint") or not ready.get("publication_operation_id"):
        return
    proof = published_proof(snapshot, stage or {}, day=receipt["business_date"], version=ready.get("snapshot_id"))
    if proof:
        proof.update(fingerprint=ready["ready_fingerprint"], operation=ready["publication_operation_id"])
        _attach(runtime, receipt, "wb_day", proof)


def _load_proof(path, digest):
    if not re.fullmatch("[a-f0-9]{64}", digest or ""):
        return {}
    try:
        proof = json.loads((path.parent.parent / "wb-bot-evidence" / ("proof-" + digest + ".json")).read_text())
        return proof if _document_digest(proof) == digest else {}
    except (ValueError, OSError):
        return {}


def daily_coverage(history, day, field="coverage"):
    """Count the union of observations for this profile and day, against the latest frozen roster.
    Day counts never supply a value or freshness to the current projection.
    """
    events = [h for h in history if h.get("day") == day]
    anchor = next((h for h in reversed(events) if h.get("received") or h.get("coverage")
                   or h.get("bots", {}).get("buyer")), {})
    latest = anchor.get("received") or anchor.get("coverage") or {}
    if latest.get("date") != day or not latest.get("profile") or not latest.get("roster"):
        return {}
    roster = set(latest["roster"])
    eligible = [h[field] for h in events if h.get(field) and h[field].get("date") == day
                and h[field].get("profile") == latest["profile"]
                and (field == "received" or h.get("publication") == "confirmed")]
    if not eligible or field in anchor.get("evidence_errors", []):
        return {}
    result = dict(date=day, population=len(roster), scope="measurement_roster")
    obligations = latest.get("obligations") or {"required": [], "unknown": sorted(roster)}
    required = set(obligations["required"])
    unknown = obligations["unknown"]
    result["required"] = dict(population=len(required), unresolved=len(unknown),
                              unresolved_ids=unknown[:25], mode="shadow")
    for label in ("wallet", "discount"):
        ids = {int(nm) for proof in eligible for nm in proof[label]}
        missing = sorted(roster - ids)
        result[label] = {"covered": len(roster) - len(missing), "missing": missing[:25]}
        remaining = sorted(required - ids)
        result["required"][label] = dict(covered=len(required) - len(remaining), missing=remaining[:25])
    result["required"]["complete"] = (None if unknown else all(
        not result["required"][label]["missing"] for label in ("wallet", "discount")))
    return result


def schedule_state(runtime, history, now):
    """A missing receipt is only meaningful for an enabled, known schedule outside a hold."""
    from packages.application.business_data_cycle_dispatch import latest_slot
    from packages.application.business_data_maintenance_pause import load_state
    from packages.application.business_data_schedule_profile import load_selector, effective_core, WAREHOUSE_TIMER
    from packages.business_time import current_business_date_iso
    if not getattr(runtime, "runtime_dir", None):
        return {}
    root = Path(runtime.runtime_dir)
    try:
        instant = datetime.fromisoformat(str(now).replace("Z", "+00:00"))
        slot = latest_slot(instant)
        if not load_selector(root):
            return {}
        pause = load_state(root) or {}
        paused = bool(pause and pause["phase"] != "restored")
        disabled = not paused and effective_core(root)[WAREHOUSE_TIMER][0] != "enabled"
        latest = next((h for h in reversed(history) if not h.get("manual")), {})
        occupied = root / ".business-data-cycle-occupied-tick.json"
        busy = occupied.exists() and json.loads(occupied.read_text()).get("slot_utc") == slot
        known = max(_time(latest.get("slot")), _time(pause.get("updated_at")))
        # Allow the calendar tick and dispatcher to hand off. A held tick has no collection debt.
        missed = (not paused and not disabled and not busy and known < _time(slot) and _time(now) - _time(slot) >= 300
                  and latest.get("execution") not in {"accepted", "running"})
        # One episode until an actual launch or maintenance boundary advances this anchor.
        return dict(paused=paused, disabled=disabled, missed=missed, missed_anchor=str(known), occupied=busy,
                    slot=slot, day=current_business_date_iso(instant))
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError):
        return {}


def _time(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0


def _read(path):
    # A receipt is atomically replaced. Size and mtime can both survive a
    # replacement, so include the file identity when caching its projection.
    stat = path.stat()
    return _read_revision(path, (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns), stat.st_size)


@lru_cache(maxsize=4096)
def _read_revision(path, revision, length):
    if length > 256 * 1024:
        return {}
    receipt = json.loads(path.read_text())
    if path.name.startswith("check-") and isinstance(receipt, dict) and receipt.get("manual") is True:
        return receipt
    if not isinstance(receipt, dict) or receipt.get("trigger_kind") not in {"manual", "scheduled"}:
        return {}
    return _cycle_event(path, receipt)


def _repaired_dates(stages, requested_day=None):
    """Dated Ready receipts clear only that publication debt, never today's task or login."""
    dates = {}
    closed = stages.get("closed_ready") or {}
    if closed.get("status") in {"complete", "degraded"}:
        try:
            proofs = json.loads(closed["versions"]["closed_ready_proofs"])
        except (KeyError, TypeError, ValueError):
            proofs = []
        for proof in proofs if isinstance(proofs, list) else ():
            if (isinstance(proof, dict) and proof.get("snapshot_id") and proof.get("bundle_version")
                    and proof.get("operation_id") and proof.get("attempt_id")
                    and re.fullmatch(r"sha256:[a-f0-9]{64}", str(proof.get("after_digest")))
                    and proof.get("as_of_date") and _time(proof.get("refreshed_at"))):
                dates[proof["as_of_date"]] = proof["refreshed_at"]
    ready = stages.get("final_ready") or {}
    version = ready.get("versions") or {}
    target = version.get("as_of_date")
    if (ready.get("status") in {"complete", "degraded"} and target and (not requested_day or requested_day == target)
            and version.get("publication_operation_id") and version.get("publication_attempt_id")
            and version.get("snapshot_id") and version.get("bundle_version") and _time(version.get("refreshed_at"))
            and re.fullmatch(r"sha256:[a-f0-9]{64}", str(version.get("ready_fingerprint")))):
        dates[target] = version["refreshed_at"]
    return dates


def _cycle_event(path, receipt):
    stages = {s["stage"]: s for s in receipt.get("stages", [])}
    repairs = _repaired_dates(stages, receipt.get("recovery_as_of_date"))
    if receipt.get("trigger_kind") == "manual" or receipt.get("recovery_as_of_date"):
        return (dict(manual=True, slot=receipt["slot_utc"], cycle=path.stem, repairs=repairs, bots={})
                if repairs else {})
    ready = stages.get("final_ready") or {}
    terminal = receipt.get("status") in {"complete", "degraded", "interrupted", "failed"}
    publication = ("confirmed" if ready.get("status") in {"complete", "degraded"}
                   else "unconfirmed" if terminal else "pending")
    return dict(cycle=path.stem, slot=receipt.get("slot_utc", ""), day=receipt.get("business_date"),
                publication=publication, execution=receipt.get("status"), terminal=terminal, repairs=repairs,
                bots=receipt.get("wb_bots") or {},
                tracked=bool(receipt.get("wb_status_version") or receipt.get("wb_bots")),
                evidence_errors=[field for field, key in (("received", "wb_received"), ("coverage", "wb_day"))
                                 if (receipt.get(key) or {}).get("error")],
                received_digest=(receipt.get("wb_received") or {}).get("proof"),
                coverage_digest=(receipt.get("wb_day") or {}).get("proof"))


@lru_cache(maxsize=8)
def _session_times(directory, directory_mtime):
    # Cycle receipts are replaced atomically. Cache by directory revision and
    # reuse parsed receipts. No SKU evidence, publication or database reads.
    times = {key: [] for key in LABELS}
    for path in directory.glob("*.json"):
        if not re.fullmatch("[a-f0-9]{32}", path.stem):
            continue
        try:
            row = _read(path)
            slot = _time(row.get("slot"))
            if not slot or row.get("manual"):
                continue
            for key in LABELS:
                stamp = (row.get("bots", {}).get(key) or {}).get("last_success")
                instant = _time(stamp)
                if instant >= slot:
                    times[key].append((instant, stamp))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return {key: sorted(rows, reverse=True) for key, rows in times.items()}


def last_session_times(runtime, now):
    """Most recent working reads, independent of access checks and retries."""
    directory = Path(runtime.runtime_dir) / "sheet-vitrina-cycles"
    try:
        times = _session_times(directory, directory.stat().st_mtime_ns)
    except OSError:
        return {}
    cutoff = _time(now)
    return {key: next((stamp for at, stamp in rows if at <= cutoff), "") for key, rows in times.items()}


def recent(runtime):
    """Read each unchanged receipt once. Load detailed SKU evidence for the latest day only."""
    from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore, CycleConflict
    if not getattr(runtime, "runtime_dir", None):
        return []
    store = CycleReceiptStore(runtime.runtime_dir, None)
    history = []
    for directory, pattern in ((store.root, "*.json"), (_folder(runtime), "check-*.json")):
        for path in directory.glob(pattern):
            if directory == store.root and not re.fullmatch("[a-f0-9]{32}", path.stem):
                continue
            try:
                row = _read(path)
                if row and row.get("execution") in {"accepted", "running"}:
                    # Detect a lost owner even if the file itself has not changed.
                    row = _cycle_event(path, store.read(path.stem))
                if row and _time(row.get("slot")):
                    history.append((path, row))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, CycleConflict):
                continue
    history.sort(key=lambda pair: _time(pair[1]["slot"]))
    day = next((h["day"] for _, h in reversed(history) if h.get("day")), None)
    result = []
    for path, row in history:
        if day and row.get("day") == day:
            row = dict(row, evidence_errors=list(row["evidence_errors"]))
            for field in ("received", "coverage"):
                digest = row[field + "_digest"]
                row[field] = _load_proof(path, digest)
                if digest and not row[field]:
                    row["evidence_errors"].append(field)
        result.append(row)
    return result


def manual_evidence(key, source):
    if key == "seller":
        status = source.get("session_status")
        evidence = source.get("probe_evidence") or source.get("reason")
        state = ("valid" if status == "session_valid_canonical" and source.get("organization_confirmed") else
                 "wrong_org" if status == "session_valid_wrong_org" else
                 evidence if evidence in {"two_factor_required", "security_challenge"} else
                 "login_required" if status == "session_invalid" and evidence in {"login_page", "login_redirect"}
                 else "unknown")
        return state, source.get("checked_at", "")
    cap = source.get("capability") or {}
    direct = source.get("access") or {}
    if _time(direct.get("checked_at")) > _time(cap.get("checked_at")):
        cap = direct
    finished = source.get("finished_at", "")
    if _time(cap.get("checked_at")) > _time(finished) and cap.get("reason") not in {
            "cycle_managed", "heavy_producer_running", "buyer_session_automation_busy"}:
        reason = str(cap.get("reason") or "").removeprefix("buyer_")
        access = {"human_login_required": "login_required", "two_factor_required": "two_factor_required",
                  "security_challenge": "security_challenge"}.get(reason)
        return access or ("valid" if cap.get("session_status") in {"valid", "authenticated_surface"} else "unknown"), cap["checked_at"]
    if source.get("status") == "completed" and source.get("login_confirmed"):
        return "valid", finished
    return "unknown", ""


def _login_alert(key, since):
    # The bell uses both id and revision in its read marker. Phone and code
    # requests are steps of the same login, not different revisions.
    fingerprint = sha256(f"{key}:access:{since}".encode()).hexdigest()[:16]
    return {"id": "wb-bot-" + fingerprint, "bot": key, "type": "wb_bot",
            "title": LABELS[key] + " WB", "detail": "Требуется вход", "reason_revision": "login"}


def project(history, *, seller=None, buyer=None, now=None, schedule=None):
    """Fold by evidence time. Retention, a click and a missing price never establish login."""
    schedule = schedule or {}
    cycles = sorted((h for h in history if not h.get("manual")), key=lambda h: _time(h["slot"]))
    latest = cycles[-1] if cycles else {}
    day = schedule.get("day")
    if not day and now and _time(now):
        day = business_date_from_timestamp(str(now))
    day = day or latest.get("day")
    result = {"alerts": [], "publication": latest.get("publication", "unknown"),
              "day": day, "execution": latest.get("execution", "unknown"),
              "received": daily_coverage(cycles, day, "received"),
              "coverage": daily_coverage(cycles, day), "schedule": schedule}
    current = next((h for h in reversed(cycles) if h.get("day") == day and h.get("bots", {}).get("buyer")), {})
    result["evidence_errors"] = current.get("evidence_errors", [])
    for key, manual in (("seller", seller or {}), ("buyer", buyer or {})):
        card = dict(access="unknown", result="unknown", tasks=[], checked_at="", last_success="", verified_at="")
        incident = ""
        awaiting_read = False
        successes = {}
        proofs = []
        for event in history:
            row = event.get("bots", {}).get(key) or {}
            proofs.extend((check["at"], check["result"]) for check in row.get("checks", [])
                          if _time(check.get("at")) and check.get("result") in HUMAN | {"unknown", "valid"})
            if row.get("access") and _time(row.get("checked_at")):
                proofs.append((row["checked_at"], row["access"]))
            if _time(row.get("verified_at")):
                proofs.append((row["verified_at"], "valid"))
        access, checked = manual_evidence(key, manual)
        if _time(checked):
            proofs.append((checked, access))
        for event in cycles:
            row = event.get("bots", {}).get(key) or {}
            if not row:
                continue
            card["cycle"] = event["cycle"]
            read_at = row.get("last_success")
            if _time(read_at) < _time(event["slot"]):
                read_at = ""
            if _time(read_at) > _time(card["last_success"]):
                card["last_success"] = read_at
            if row.get("result"):
                card.update(result=row["result"], tasks=row.get("tasks", []), retried=row.get("retried", False),
                            next_retry_at=row.get("next_retry_at", ""))
                if row["result"] == "success":
                    card["last_full"] = read_at
                for task in card["tasks"]:
                    identity = (task["source"], task.get("role", ""))
                    success = task.get("last_success")
                    if _time(success) >= _time(event["slot"]) and _time(success) > _time(successes.get(identity)):
                        successes[identity] = success
            # Track successful work separately from explicit login confirmation.
            if _time(read_at) and (key == "buyer" or row.get("access") == "valid"):
                proofs.append((read_at, "read"))
        card["tasks"] = [{**task, "last_success": successes.get((task["source"], task.get("role", "")), "")}
                         for task in card["tasks"]]
        # An old verified_at may accompany a later failed check. On equal
        # timestamps, explicit human evidence wins over that earlier proof.
        for checked, state in sorted(proofs, key=lambda item: (_time(item[0]), item[1] in HUMAN)):
            if state == "read":
                if not incident:
                    awaiting_read = False
                continue
            card.update(access=state, checked_at=checked)
            if state in HUMAN:
                incident = incident or checked
                awaiting_read = False
            elif state == "valid":
                card["verified_at"] = checked
                if incident:
                    # The operator no longer needs to act. A later explicit
                    # request must get a new read marker even before a new price.
                    incident = ""
                    awaiting_read = True
        if card["access"] == "valid" and now and not 0 <= _time(now) - _time(card["checked_at"]) <= 3 * 3600:
            card["access"] = "unknown"
        if manual.get("running"):
            card["running"] = True
        if incident:
            card["incident_since"] = incident
        if awaiting_read:
            card["awaiting_read"] = True
        card["needs_login"] = bool(incident)
        # A blocked login alone is not a failed reading. Preserve unrelated
        # failures even if a subsequent manual check asks for login.
        card["collection_failed"] = card["result"] in {"failed", "partial"} and any(
            task.get("failed_count") or task.get("reason") not in BUYER_LOGIN_REASONS
            for task in card["tasks"] or [{}])
        if card["needs_login"]:
            result["alerts"].append(_login_alert(key, incident))
        result[key] = card
    repaired_at = {}
    for event in history:
        for date, timestamp in event.get("repairs", {}).items():
            repaired_at[date] = max(repaired_at.get(date, 0), _time(timestamp))
    gaps = {}
    for cycle in cycles:
        target = cycle.get("day")
        if cycle["publication"] == "confirmed":
            gaps.pop(target, None)
        elif (cycle["publication"] == "unconfirmed" and cycle.get("tracked", True)
              and repaired_at.get(target, 0) <= _time(cycle.get("slot"))):
            gaps.setdefault(target, cycle["slot"])
    if gaps:
        result["publication_gap_since"] = next(iter(gaps.values()))
        result["publication_gap_days"] = list(gaps)
    return result
