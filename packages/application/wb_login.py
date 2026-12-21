"""WB login evidence. Two small, atomic records, independent of the collection ledger."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import stat
import tempfile
import time

from packages.application.wb_bot_status import HUMAN, LABELS, _login_alert, _time, last_session_times

FRESH_SECONDS = 300
RETRY_SECONDS = 30
LOG = logging.getLogger(__name__)


def utc():
    return datetime.now(timezone.utc).isoformat()


def check_order():
    """Fixed-width attempt order captured before the probe, not during persistence."""
    return str(time.time_ns()).zfill(20)


def fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def seller_profile(path, supplier):
    if not supplier:
        return ""
    try:
        stat = Path(path).stat()
    except OSError:
        return ""
    return fingerprint(supplier, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def buyer_profile(run, profile):
    return fingerprint(run, profile) if profile else ""


def profile(entry, key):
    try:
        if key == "seller":
            config = entry.seller_portal_recovery._config()
            return seller_profile(config.storage_state_path, config.canonical_supplier_id)
        from apps.wb_buyer_chrome_price import _generation_without_probe
        refs = _generation_without_probe()
        return buyer_profile(refs["auth_run_reference"], refs["profile_reference"])
    except (AttributeError, OSError, RuntimeError, ValueError):
        return ""


def _path(root, key):
    # Chrome drops privileges before reading WB. Use its existing private
    # state directory so the first observation is visible before batch exit.
    if key == "buyer":
        from apps.wb_buyer_chrome_price import HOSTED_RUNTIME, runtime
        if Path(root) == HOSTED_RUNTIME:
            return runtime.STATE / "login-evidence.json"
    return Path(root) / "wb-login" / (key + ".json")


def read(root, key):
    try:
        fd = os.open(_path(root, key), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > 8192:
                raise ValueError("invalid evidence file")
            data = json.loads(stream.read(8192))
            if (not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values())
                    or data.get("access") not in HUMAN | {"unknown", "valid"}
                    or not _time(data.get("checked_at"))
                    or any(k in data and not _time(data[k]) for k in ("incident", "requested_at", "confirmed_at"))):
                raise ValueError("invalid WB login evidence")
            return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"unavailable": True}


def _later(instant, order, old, prefix, *, tie=False):
    previous = _time(old.get(prefix + "_at"))
    if instant != previous:
        return instant > previous
    then = old.get(prefix + "_order", "")
    # Only the order of the checks is meaningful, never that of their delivery.
    if order and then and order != then:
        return order > then
    return tie


def fold(old, access, checked, generation, source, *, order="", current=False):
    """Keep separate decision and check times. Unproved ties never clear a request."""
    state = dict(old)
    state.pop("unavailable", None)
    instant = _time(checked)
    if not instant or access not in HUMAN | {"unknown", "valid"}:
        return state
    if access == "valid" and not generation:
        access = "unknown"
    if (access == "valid" and old.get("incident") and old.get("requested_profile")
            and old["requested_profile"] != generation and not current):
        return state
    if (access in HUMAN and _later(instant, order, old, "confirmed", tie=True)
            and _later(instant, order, old, "requested", tie=not old.get("requested_order"))):
        state.update(requested_at=checked, requested_order=order, requested_profile=generation,
                     incident=old.get("incident") or checked)
    if access == "valid" and _later(instant, order, old, "confirmed"):
        state.update(confirmed_at=checked, confirmed_order=order, confirmed_profile=generation)
        if _later(instant, order, old, "requested"):
            state.pop("incident", None)
    rank = lambda value: 2 if value in HUMAN else int(value == "valid")
    if _later(instant, order, old, "checked", tie=rank(access) > rank(old.get("access"))):
        state.update(checked_at=checked, checked_order=order, access=access, profile=generation, source=source)
    return state


def record(root, key, access, checked, generation, source, *, order="", current=False):
    target = _path(root, key)
    if target.parent.name == "wb-login":
        target.parent.mkdir(mode=0o700, exist_ok=True)
    # Lock the stable directory, not an inode replaced on each write. GET
    # sees either complete version without waiting for a writer or SQLite.
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        deadline = time.monotonic() + .2
        while True:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.005)
        old = read(root, key)
        if old.get("unavailable") and access == "unknown":
            return
        data = fold(old, access, checked, generation, source, order=order, current=current)
        if not data or old == data:
            return
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            try:
                stream.write(json.dumps(data).encode())
                stream.flush()
                if os.geteuid() == 0:
                    owner = os.fstat(directory)
                    os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
                os.fsync(stream.fileno())
                os.replace(stream.name, target)
            finally:
                Path(stream.name).unlink(missing_ok=True)
    finally:
        os.close(directory)


def observe(*args, **kwargs):
    try:
        record(*args, **kwargs)
    except (OSError, ValueError):
        # The observation must not change or repeat the external operation.
        LOG.warning("WB login persistence unavailable for %s", args[1])


_CHROME = ContextVar("wb_chrome_login_reader", default=None)


@contextmanager
def chrome_scope(root, references=None):
    """Bind evidence to the original generation, before opening any browser."""
    from apps.wb_buyer_chrome_price import _generation_without_probe
    token = _CHROME.set((root, references or _generation_without_probe(), check_order()))
    try:
        yield
    finally:
        _CHROME.reset(token)


def chrome_observation(access, checked, source):
    from apps.wb_buyer_chrome_price import _generation_without_probe
    active = _CHROME.get()
    if not active:
        return
    root, refs, order = active
    try:
        if refs != _generation_without_probe():
            return
    except (OSError, ValueError):
        return
    generation = buyer_profile(refs["auth_run_reference"], refs["profile_reference"])
    observe(root, "buyer", access, checked, generation, source, order=order, current=True)


def fresh(state, generation, now):
    limit = RETRY_SECONDS if state.get("access") == "unknown" else FRESH_SECONDS
    return bool((generation or state.get("access") == "unknown") and state.get("profile") == generation
                and 0 <= _time(now) - _time(state.get("checked_at")) < limit)


def _login_resolved(state):
    # fold() closes an incident only on a later confirmation. A profile can
    # change after recovery: that invalidates the badge, not this decision.
    return bool(not state.get("incident") and state.get("confirmed_profile") and _time(state.get("confirmed_at")))


def alerts(root):
    rows = {key: read(root, key) for key in LABELS}
    unavailable = [key for key, state in rows.items() if state.get("unavailable")]
    # An absent list entry is never a resolution. Only send the last proved
    # decision for each bot, even if a more recent check was inconclusive.
    result = {"notifications": [], "decisions": {}}
    for key, state in rows.items():
        incident = state.get("incident")
        prefix = "requested" if incident else "confirmed"
        if incident:
            result["notifications"].append(_login_alert(key, incident))
        elif not _login_resolved(state):
            continue
        at = _time(state.get(prefix + "_at"))
        if at:
            result["decisions"][key] = {
                "status": "required" if incident else "confirmed",
                "at": round(at * 1_000_000), "order": state.get(prefix + "_order", ""),
            }
    if unavailable:
        result["unavailable"] = unavailable
    return result


def cards(entry):
    root = entry.runtime.runtime_dir
    now = entry.now_factory()
    sessions = last_session_times(entry.runtime, now)
    bots = {}
    for key in LABELS:
        state = read(root, key)
        generation = profile(entry, key)
        current = fresh(state, generation, now)
        confirmed = state.get("confirmed_at", "") if generation and state.get("confirmed_profile") == generation else ""
        remaining = FRESH_SECONDS - (_time(now) - _time(state.get("checked_at")))
        bots[key] = dict(unavailable=bool(state.get("unavailable")), needs_login=bool(state.get("incident")),
                         login_resolved=_login_resolved(state),
                         access=state.get("access") if current else "unknown",
                         last_success=sessions.get(key, ""),
                         confirmed_at=confirmed if _time(confirmed) <= _time(now) else "",
                         valid_for_ms=int(remaining * 1000) if current and state["access"] == "valid" else 0,
                         checked_at=state.get("checked_at", ""), fresh=current)
    from packages.application.sheet_vitrina_v1_cycle_guest import card
    bots["guest"] = card(entry.runtime, now)
    return {"bots": bots}


@contextmanager
def claim(root, key):
    """One active background operation per profile, released even on process exit."""
    path = Path(root) / "wb-login"
    path.mkdir(mode=0o700, exist_ok=True)
    with (path / (key + ".lock")).open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _probe(entry, key, generation, source):
    from packages.application.wb_bot_status import manual_evidence
    if key == "seller":
        from apps.seller_portal_automation_guard import seller_portal_automation_lock
        from uuid import uuid4
        with seller_portal_automation_lock(runtime_dir=entry.runtime.runtime_dir, owner="wb_login",
                purpose=source, run_id=uuid4().hex, expected_max_seconds=62, inherit_operation=True):
            controller = entry.seller_portal_recovery
            if controller.read_status(launcher_download_path="", with_probe=False).get("running"):
                return None
            data = controller.check_session(launcher_download_path="")
            raw = data.get("current_storage_probe") or {}
            checked = raw.get("checked_at") or entry.now_factory().isoformat()
            access, checked = manual_evidence(key, {**data, "session_status": data["status"],
                "checked_at": checked, "probe_evidence": raw.get("reason")})
    else:
        from apps.wb_buyer_chrome_price import read_access
        raw = read_access(runtime_dir=entry.runtime.runtime_dir)
        if raw.get("reason") in {"heavy_producer_running", "buyer_session_automation_busy"}:
            return None
        confirmed = raw.get("authenticated_session_proof") is True and raw.get("status") == "access_confirmed"
        checked = raw.get("session_checked_at") or entry.now_factory().isoformat()
        access, checked = manual_evidence(key, {"access": {"checked_at": checked,
            "session_status": "authenticated_surface" if confirmed else "probe_error", "reason": raw.get("reason")}})
    if generation != profile(entry, key):
        return None
    return access, checked


def refresh_one(entry, key, source):
    from apps.seller_portal_automation_guard import SellerPortalAutomationBusy, _reserved_cycle_slot
    from packages.application.business_data_heavy_admission import heavy_admission_status
    root = Path(entry.runtime.runtime_dir)
    with claim(root, key) as acquired:
        if not acquired:
            return
        generation = profile(entry, key)
        if fresh(read(root, key), generation, entry.now_factory()):
            return
        if key == "seller" and entry.seller_portal_recovery.read_status(
                launcher_download_path="", with_probe=False).get("running"):
            return
        if source == "settings":
            status = heavy_admission_status(root)
            if (status["ready"] and not status["idle"]) or _reserved_cycle_slot(root, _time(entry.now_factory()), 120):
                return
        order = check_order()
        try:
            fact = _probe(entry, key, generation, source)
        except SellerPortalAutomationBusy:
            return
        except (OSError, ValueError, RuntimeError):
            LOG.warning("WB login check unavailable for %s", key)
            fact = ("unknown", entry.now_factory().isoformat())
        if fact:
            record(root, key, *fact, generation, source, order=order, current=True)


def _refresh_settings(entry, keys):
    # The buyer reader holds the heavy lease. Starting both workers at
    # once could starve the seller for the entire retry window. Share one
    # sequential pass across tabs, rechecking freshness and priority per bot.
    with claim(entry.runtime.runtime_dir, "settings") as acquired:
        if acquired:
            for key in keys:
                try:
                    refresh_one(entry, key, "settings")
                except (OSError, ValueError, RuntimeError):
                    LOG.warning("WB settings login check unavailable for %s", key)


def request_refresh(entry, *, opening=""):
    from packages.application.business_data_procedure_admission import admitted_thread
    result = cards(entry)
    keys = [key for key, card in result["bots"].items()
            if key in LABELS and not card["fresh"] and not (key == opening and card["needs_login"])]
    if keys:
        admitted_thread(entry.runtime.runtime_dir, name="wb-login-settings",
                        target=_refresh_settings, args=(entry, keys)).start()
    return result


def cycle_start(entry, receipt):
    """Only for an admitted scheduled epoch. Source probes still guard actual reads."""
    from packages.application.wb_buyer_session import WbBuyerChromeAuthController
    from packages.application.wb_buyer_cycle_stage import load_policy
    from packages.application.business_data_cycle_dispatch import latest_slot
    if (receipt.get("trigger_kind") != "scheduled" or receipt.get("recovery_as_of_date")
            or latest_slot(entry.now_factory()) != receipt.get("slot_utc")):
        return
    for key in LABELS:
        try:
            if key == "buyer":
                if (not isinstance(getattr(entry, "buyer_session_recovery", None), WbBuyerChromeAuthController)
                        or load_policy(entry.runtime.runtime_dir)["mode"] != "cycle"):
                    continue
            elif not getattr(entry, "seller_portal_recovery", None):
                continue
            refresh_one(entry, key, "cycle")
        except (OSError, ValueError, RuntimeError):
            LOG.warning("WB login preflight unavailable for %s", key)
