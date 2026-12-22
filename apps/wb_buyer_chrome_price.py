"""Read two labelled buyer prices with the saved official Chrome profile.

No cookies leave Chrome.  The scalar SPP input stays empty: an account page and
two visible prices do not establish the expected buyer identity or comparable
variant, destination and payment context for a global SPP calculation.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import signal
import stat
import subprocess
import sys
import time
from typing import Any, Mapping
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import wb_buyer_chrome_auth as auth  # noqa: E402
from apps import wb_buyer_chrome_runtime as runtime  # noqa: E402
from apps import wb_buyer_session_recovery as legacy  # noqa: E402
from packages.application.business_data_heavy_admission import (  # noqa: E402
    HeavyAdmissionBusy, heavy_admitted, require_heavy_owner,
)

from packages.application.owned_history_worker_capability import inherited_lock_proof, lock_proof  # noqa: E402

HOSTED_RUNTIME = Path("/opt/wb-core-runtime/state")


def _collection_runtime(runtime_dir: Path | None) -> Path:
    return Path(runtime_dir) if runtime_dir is not None else Path(os.environ.get("REGISTRY_UPLOAD_RUNTIME_DIR", str(HOSTED_RUNTIME)))


def _reader_fds(guard_fd: int, runtime_dir: Path) -> tuple[int, ...]:
    # The parent retains admission through cleanup. Inherit these descriptors
    # as well so killing the parent cannot release exclusion under live Chrome.
    owner = require_heavy_owner(runtime_dir)
    assert owner.fd is not None and owner._maintenance is not None and owner._maintenance.fd is not None
    # Resolve the root-only path before setpriv drops all supplementary groups.
    lock_proof(owner.fd, runtime_dir / ".business-data-heavy-admission.lock", mode="WRITE", parent_pid=os.getpid())
    lock_proof(owner._maintenance.fd, runtime_dir / ".business-data-procedure-admission.lock", mode="READ", parent_pid=os.getpid())
    return (guard_fd, owner.fd, owner._maintenance.fd)



def _runner_lock_proof(heavy_fd: int, maintenance_fd: int, runtime_dir: Path) -> None:
    """Bind inherited native locks after dropping access to the private runtime."""
    if not runtime_dir.is_absolute() or str(runtime_dir) != os.path.normpath(str(runtime_dir)):
        raise RuntimeError("buyer runner requires canonical runtime path")
    if heavy_fd == maintenance_fd:
        raise RuntimeError("buyer runner requires distinct lock descriptions")
    identities = set()
    for fd, name, mode in (
        (heavy_fd, ".business-data-heavy-admission.lock", "WRITE"),
        (maintenance_fd, ".business-data-procedure-admission.lock", "READ"),
    ):
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != 0
                or stat.S_IMODE(opened.st_mode) != 0o600 or opened.st_nlink != 1
                or os.readlink(f"/proc/self/fd/{fd}") != str(runtime_dir / name)):
            raise RuntimeError("buyer runner lock descriptor identity invalid")
        identities.add((opened.st_dev, opened.st_ino))
        inherited_lock_proof(fd, mode=mode, parent_pid=os.getppid())
    if len(identities) != 2:
        raise RuntimeError("buyer runner requires distinct lock identities")


class BatchInterrupted(BaseException):
    """Escape card-level error handling so the browser cleanup always runs."""


# The popup is the sole price source. Neither crossed-out reference prices nor
# the separate business offer can silently become a buyer payment price.
PRICE_DETAIL = r"""(() => {
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.display !== 'none' &&
      s.visibility === 'visible' && Number(s.opacity) > 0;
  };
  const money = text => {
    const match = String(text || '').match(/\d[\d\s\u00a0.,]*\s*₽/);
    if (!match) return null;
    let value = match[0].replace(/[^\d,.]/g, '').replace(',', '.');
    if (/\.\d{3}(?:\.|$)/.test(value)) value = value.replace(/\./g, '');
    const number = Number(value);
    return Number.isFinite(number) && number > 0 && number < 10000000 ? number : null;
  };
  const title = [...document.querySelectorAll('h1,h2,h3,h4,h5,[class*="title"]')]
    .find(el => visible(el) && String(el.innerText || '').trim() === 'Детализация цены');
  if (!title) return {wallet:null, nonwallet:null};
  let popup = title;
  for (let index = 0; index < 6 && popup.parentElement; index++) {
    const next = popup.parentElement, text = String(next.innerText || '');
    if (text.length > 2400) break;
    popup = next;
    if (/с WB Кошельком/i.test(text) && /без WB Кошелька/i.test(text)) break;
  }
  // Read visible text nodes, excluding reference prices even when the strike
  // comes from a CSS class. Flattening innerText first loses that distinction.
  const pieces = [], walker = document.createTreeWalker(popup, NodeFilter.SHOW_TEXT);
  while (walker.nextNode() && pieces.length < 120) {
    const node = walker.currentNode;
    let element = node.parentElement, excluded = false;
    if (!element || !visible(element)) continue;
    while (element && popup.contains(element)) {
      const style = getComputedStyle(element);
      if (!visible(element) || ['DEL', 'S'].includes(element.tagName) ||
          style.textDecorationLine.includes('line-through')) { excluded = true; break; }
      if (element === popup) break;
      element = element.parentElement;
    }
    if (!excluded && String(node.nodeValue || '').trim()) pieces.push(String(node.nodeValue).trim());
  }
  const content = pieces.join(' ');
  const labelled = /(\d[\d\s\u00a0.,]*\s*₽)\s*(с\s*WB\s*Кошельком|без\s*WB\s*Кошелька)/gi;
  const result = {wallet:null, nonwallet:null};
  for (const match of content.matchAll(labelled)) {
    const value = money(match[1]);
    if (value === null) continue;
    const key = /^без/i.test(match[2]) ? 'nonwallet' : 'wallet';
    if (result[key] !== null && result[key] !== value) return {wallet:null, nonwallet:null};
    result[key] = value;
  }
  return result;
})()"""

OPEN_DETAIL = r"""(() => {
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility === 'visible';
  };
  if ([...document.querySelectorAll('h1,h2,h3,h4,h5')].some(el =>
      visible(el) && String(el.innerText || '').trim() === 'Детализация цены')) return true;
  const choices = [...document.querySelectorAll('[class*="price"]')]
    .filter(el => visible(el) && /^\s*[\d\s\u00a0]+\s*₽\s*$/.test(String(el.innerText || '')) &&
      !String(el.closest('del')?.innerText || '').trim()).slice(0, 20);
  const control = choices.find(el => {
    const rect = el.getBoundingClientRect();
    return rect.x > innerWidth * .4 && rect.y < innerHeight * .8;
  });
  if (!control) return false;
  const clickable = control.closest('button,[role="button"],a') || control;
  clickable.click();
  return true;
})()"""


def _unknown(nm_id: int, reason: str = "authenticated_price_unavailable") -> dict[str, Any]:
    return {
        "status": "price_unavailable", "reason": reason, "nm_id": nm_id,
        "authenticated_buyer_price": None, "wallet_price": None, "normal_price": None,
        "payment_context": "wallet_and_nonwallet_separate", "destination_context": {"status": "unknown"},
        "variant_context": {"status": "unknown"}, "measured_at": datetime.now(timezone.utc).isoformat(),
        "source_method": "chrome_visible_price_detail", "source_endpoint": "https://www.wildberries.ru/",
        "session_status": "probe_error", "account_fingerprint_available": False,
        "authenticated_session_proof": False, "persistent_profile": True,
    }


def _labelled_prices(value: Any) -> tuple[float | None, float | None]:
    if not isinstance(value, Mapping):
        return None, None
    def valid(raw: Any) -> float | None:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        number = float(raw)
        return number if 0 < number < 10_000_000 else None
    return valid(value.get("wallet")), valid(value.get("nonwallet"))


def _evaluate(pipe: auth.ChromePipe, session: str, expression: str) -> Any:
    result = pipe.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": False}, session=session)
    if result.get("exceptionDetails"):
        return None
    value = result.get("result")
    return value.get("value") if isinstance(value, Mapping) else None


def _product_target(pipe: auth.ChromePipe, nm_id: int) -> str:
    expected = f"/catalog/{nm_id}/detail.aspx"
    targets = pipe.call("Target.getTargets").get("targetInfos") or []
    for target in targets[:30]:
        parsed = urlparse(str(target.get("url") or ""))
        if target.get("type") == "page" and parsed.hostname == "www.wildberries.ru" and parsed.path == expected:
            return str(target.get("targetId") or "")
    return ""


def _read_in_runner(nm_id: int, *, access_only: bool = False) -> dict[str, Any]:
    if os.geteuid() == 0 or not 0 < nm_id < 1_000_000_000_000:
        return _unknown(nm_id, "invalid_nm_id")
    result = _unknown(nm_id)
    env = {
        "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "DISPLAY": auth.DISPLAY,
        "XAUTHORITY": str(runtime.STATE / "price.Xauthority"), "HOME": str(runtime.PROFILE),
        "XDG_CONFIG_HOME": str(runtime.PROFILE), "XDG_CACHE_HOME": str(runtime.PROFILE),
    }
    xvfb = chrome = openbox = None
    pipe = None
    try:
        xauth = runtime.STATE / "price.Xauthority"
        xauth.touch(mode=0o600)
        os.chmod(xauth, 0o600)
        subprocess.run(["xauth", "-f", str(xauth), "add", auth.DISPLAY, "MIT-MAGIC-COOKIE-1", os.urandom(16).hex()], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        xvfb = auth._spawn(["Xvfb", auth.DISPLAY, "-screen", "0", "1600x900x24", "-nolisten", "tcp", "-auth", str(xauth)], "price-xvfb.log", env=env)
        auth._wait_display(xvfb)
        openbox = auth._spawn(["openbox", "--sm-disable"], "price-openbox.log", env=env)
        chrome, pipe = auth._launch_chrome(runtime.CHROME, env, run_id="buyer-price", generation=1, diagnostic=False)
        deadline = time.monotonic() + 35
        surface = "unknown"
        while time.monotonic() < deadline:
            surface = pipe.visible_surface()
            if surface in {"phone", "sms", "challenge"}:
                return _observed_failure(nm_id, surface)
            if surface == "account":
                result.update(session_status="authenticated_surface", authenticated_session_proof=True, session_checked_at=datetime.now(timezone.utc).isoformat())
                break
            time.sleep(1)
        else:
            return _observed_failure(nm_id, surface)
        targets = pipe.call("Target.getTargets").get("targetInfos") or []
        account = next((target for target in targets[:30] if target.get("type") == "page" and
                        urlparse(str(target.get("url") or "")).hostname == "www.wildberries.ru" and
                        urlparse(str(target.get("url") or "")).path.startswith("/lk")), None)
        if not account:
            return _observed_failure(nm_id, "unknown")
        from packages.application.wb_login import chrome_observation
        chrome_observation("valid", result["session_checked_at"], "access" if access_only else "source")
        if access_only:
            return dict(result, status="access_confirmed", reason="", card_attempted=False)
        session = str(pipe.call("Target.attachToTarget", {"targetId": account["targetId"], "flatten": True}).get("sessionId") or "")
        if not session:
            return result
        try:
            pipe.call("Page.navigate", {"url": f"https://www.wildberries.ru/catalog/{nm_id}/detail.aspx"}, session=session)
        finally:
            pipe.call("Target.detachFromTarget", {"sessionId": session})
        previous = None
        stable = 0
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            target_id = _product_target(pipe, nm_id)
            if not target_id:
                time.sleep(1)
                continue
            session = str(pipe.call("Target.attachToTarget", {"targetId": target_id, "flatten": True}).get("sessionId") or "")
            if not session:
                time.sleep(1)
                continue
            try:
                prices = _evaluate(pipe, session, PRICE_DETAIL)
                wallet, nonwallet = _labelled_prices(prices)
                if wallet is None or nonwallet is None:
                    _evaluate(pipe, session, OPEN_DETAIL)
            finally:
                pipe.call("Target.detachFromTarget", {"sessionId": session})
            if wallet is not None and nonwallet is not None:
                current = (wallet, nonwallet)
                stable = stable + 1 if current == previous else 1
                previous = current
                if stable >= 2:
                    result.update(status="observed", reason="buyer_price_context_not_verified", wallet_price=wallet, normal_price=nonwallet,
                                  measured_at=datetime.now(timezone.utc).isoformat(), stable=True, stable_read_count=2,
                                  proof="visible_price_detail_wallet_nonwallet")
                    return result
            time.sleep(1)
        return result
    finally:
        cleanup_failed = False
        for cleanup in (
            lambda: auth._stop_chrome(chrome),
            lambda: pipe.close() if pipe is not None else None,
            lambda: auth._stop_process(openbox),
            lambda: auth._stop_process(xvfb),
        ):
            try:
                cleanup()
            except Exception:
                cleanup_failed = True
        if cleanup_failed:
            raise RuntimeError("buyer price browser cleanup failed")


def _observed_failure(nm_id, surface):
    from packages.application.wb_login import chrome_observation
    row = _session_failure(nm_id, surface)
    access = {"sms": "two_factor_required", "challenge": "security_challenge", "phone": "login_required"}
    chrome_observation(access.get(surface, "unknown"), row["session_checked_at"], "source")
    return row


def _session_failure(nm_id: int, surface: str) -> dict[str, Any]:
    # Only the existing visible DOM classifier establishes a human challenge.
    # An unknown/loading surface permits a bounded recheck; it is not OTP proof.
    reason = {'sms': 'buyer_two_factor_required', 'challenge': 'buyer_security_challenge',
              'phone': 'buyer_human_login_required'}.get(surface, 'buyer_session_probe_failed')
    explicit = surface in {'sms', 'phone', 'challenge'}
    checked = datetime.now(timezone.utc).isoformat()
    return dict(_unknown(nm_id, reason), session_checked_at=checked, status='price_unavailable' if explicit else 'probe_error',
                session_status='login_redirect' if explicit else 'probe_error',
                session_surface=surface, card_attempted=False)


def _read_product_in_batch(pipe: auth.ChromePipe, nm_id: int, account_target_id: str, *, batch_deadline: float) -> dict[str, Any]:
    """Read one card without closing the shared authenticated Chrome process."""
    result = dict(_unknown(nm_id), card_attempted=False)
    try:
        return _probe_product_in_batch(pipe, nm_id, account_target_id, result, batch_deadline=batch_deadline)
    except Exception:
        result["reason"] = "authenticated_price_probe_failed" if result["card_attempted"] else "buyer_card_setup_failed"
        return result


def _probe_product_in_batch(pipe: auth.ChromePipe, nm_id: int, account_target_id: str, result: dict[str, Any],
                            *, batch_deadline: float) -> dict[str, Any]:
    session = str(pipe.call("Target.attachToTarget", {"targetId": account_target_id, "flatten": True}).get("sessionId") or "")
    if not session:
        return result
    try:
        # Never carry one /lk proof over an entire batch.  Each card must still
        # belong to the authenticated profile after a fresh account-page check.
        pipe.call("Page.navigate", {"url": "https://www.wildberries.ru/lk"}, session=session)
        proof_deadline = min(time.monotonic() + 8, batch_deadline)
        proved = False
        while time.monotonic() < proof_deadline:
            if _evaluate(pipe, session, auth.SURFACE_EXPRESSION) == "account" and pipe.visible_surface() == "account":
                proved = True
                break
            time.sleep(0.5)
        if not proved:
            return _observed_failure(nm_id, pipe.visible_surface())
        result.update(session_status="authenticated_surface", authenticated_session_proof=True,
                      session_checked_at=datetime.now(timezone.utc).isoformat())
        result['card_attempted'] = True
        pipe.call("Page.navigate", {"url": f"https://www.wildberries.ru/catalog/{nm_id}/detail.aspx"}, session=session)
    finally:
        pipe.call("Target.detachFromTarget", {"sessionId": session})
    previous: tuple[float, float] | None = None
    stable = 0
    deadline = min(time.monotonic() + 35, batch_deadline)
    while time.monotonic() < deadline:
        target_id = _product_target(pipe, nm_id)
        if target_id:
            session = str(pipe.call("Target.attachToTarget", {"targetId": target_id, "flatten": True}).get("sessionId") or "")
            if session:
                try:
                    prices = _evaluate(pipe, session, PRICE_DETAIL)
                    wallet, nonwallet = _labelled_prices(prices)
                    if wallet is None or nonwallet is None:
                        _evaluate(pipe, session, OPEN_DETAIL)
                    elif previous == (wallet, nonwallet):
                        from packages.application.sheet_vitrina_v1_cycle_guest_chrome import zone
                        result["zone"] = zone(pipe, session)
                finally:
                    pipe.call("Target.detachFromTarget", {"sessionId": session})
                if wallet is not None and nonwallet is not None:
                    current = (wallet, nonwallet)
                    stable = stable + 1 if current == previous else 1
                    previous = current
                    if stable >= 2:
                        result.update(status="observed", reason="buyer_price_context_not_verified",
                                      wallet_price=wallet, normal_price=nonwallet,
                                      measured_at=datetime.now(timezone.utc).isoformat(), stable=True,
                                      stable_read_count=2, proof="visible_price_detail_wallet_nonwallet")
                        return result
        time.sleep(1)
    return result


def _read_batch_in_runner(nm_ids: list[int], *, on_result: Any = None, budget_seconds: float = 300) -> list[dict[str, Any]]:
    """One headed Chrome, one login proof, then bounded sequential card reads."""
    if os.geteuid() == 0 or not 1 <= len(nm_ids) <= 40 or any(not 0 < nm_id < 1_000_000_000_000 for nm_id in nm_ids):
        return [_unknown(nm_id, "invalid_nm_id") for nm_id in nm_ids]
    env = {
        "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "DISPLAY": auth.DISPLAY,
        "XAUTHORITY": str(runtime.STATE / "price.Xauthority"), "HOME": str(runtime.PROFILE),
        "XDG_CONFIG_HOME": str(runtime.PROFILE), "XDG_CACHE_HOME": str(runtime.PROFILE),
    }
    xvfb = chrome = openbox = None
    pipe = None
    def emit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if on_result is not None:
            for row in rows:
                on_result(row)
        return rows
    try:
        batch_deadline = time.monotonic() + min(300, budget_seconds)
        xauth = runtime.STATE / "price.Xauthority"
        xauth.touch(mode=0o600)
        os.chmod(xauth, 0o600)
        subprocess.run(["xauth", "-f", str(xauth), "add", auth.DISPLAY,
                        "MIT-MAGIC-COOKIE-1", os.urandom(16).hex()], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        xvfb = auth._spawn(["Xvfb", auth.DISPLAY, "-screen", "0", "1600x900x24",
                            "-nolisten", "tcp", "-auth", str(xauth)], "price-xvfb.log", env=env)
        auth._wait_display(xvfb)
        openbox = auth._spawn(["openbox", "--sm-disable"], "price-openbox.log", env=env)
        chrome, pipe = auth._launch_chrome(runtime.CHROME, env, run_id="buyer-price-batch", generation=1, diagnostic=False)
        deadline = min(time.monotonic() + 35, batch_deadline)
        surface = 'unknown'
        while time.monotonic() < deadline:
            surface = pipe.visible_surface()
            if surface == "account":
                break
            if surface in {'phone', 'sms', 'challenge'}:
                failure = _observed_failure(nm_ids[0], surface)
                return emit([dict(failure, nm_id=nm) for nm in nm_ids])
            time.sleep(1)
        else:
            failure = _observed_failure(nm_ids[0], surface)
            return emit([dict(failure, nm_id=nm) for nm in nm_ids])
        targets = pipe.call("Target.getTargets").get("targetInfos") or []
        account = next((target for target in targets[:30] if target.get("type") == "page" and
                        urlparse(str(target.get("url") or "")).hostname == "www.wildberries.ru" and
                        urlparse(str(target.get("url") or "")).path.startswith("/lk")), None)
        if not account:
            return emit([_session_failure(nm_id, "unknown") for nm_id in nm_ids])
        from packages.application.wb_login import chrome_observation
        chrome_observation("valid", datetime.now(timezone.utc).isoformat(), "source")
        account_target_id = str(account.get("targetId") or "")
        results: list[dict[str, Any]] = []
        consecutive_failures = 0
        profile_stat = runtime.PROFILE.stat()
        profile_identity = (profile_stat.st_dev, profile_stat.st_ino)
        for position, nm_id in enumerate(nm_ids):
            current_profile = runtime.PROFILE.stat()
            if (current_profile.st_dev, current_profile.st_ino) != profile_identity:
                rest = [_unknown(item, "buyer_profile_generation_changed") for item in nm_ids[position:]]
                results.extend(emit(rest))
                break
            if time.monotonic() >= batch_deadline:
                rest = [_unknown(item, "authenticated_price_batch_budget_exhausted") for item in nm_ids[position:]]
                results.extend(rest)
                if on_result is not None:
                    for row in rest:
                        on_result(row)
                break
            row = _read_product_in_batch(pipe, nm_id, account_target_id, batch_deadline=batch_deadline)
            results.append(row)
            if on_result is not None:
                on_result(row)
            consecutive_failures = 0 if row.get("status") == "observed" else consecutive_failures + 1
            if row.get("session_status") == "login_redirect" or row.get("reason") == "buyer_session_probe_failed":
                rest = [dict(row, nm_id=item) for item in nm_ids[position + 1:]]
                results.extend(rest)
                if on_result is not None:
                    for remaining in rest:
                        on_result(remaining)
                break
            if consecutive_failures >= 3:
                rest = [_unknown(item, "authenticated_price_batch_probe_failures") for item in nm_ids[position + 1:]]
                results.extend(emit(rest))
                break
        return results
    finally:
        cleanup_failed = False
        for cleanup in (
            lambda: auth._stop_chrome(chrome),
            lambda: pipe.close() if pipe is not None else None,
            lambda: auth._stop_process(openbox),
            lambda: auth._stop_process(xvfb),
        ):
            try:
                cleanup()
            except Exception:
                cleanup_failed = True
        if cleanup_failed:
            raise RuntimeError("buyer batch browser cleanup failed")


def _parse_batch_lines(output: str | bytes, nm_ids: list[int]) -> dict[int, dict[str, Any]]:
    rows: dict[int, dict[str, Any]] = {}
    requested = set(nm_ids)
    content = output.decode("utf-8", "replace") if isinstance(output, bytes) else output
    for line in content.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(row, dict) and type(row.get("nm_id")) is int and row["nm_id"] in requested:
            rows.setdefault(row["nm_id"], row)
    return rows


def run_inherited_reader(runtime_dir: Path, command: list[str], *, budget_seconds: float,
                         input_payload: dict | None = None, extra_fds: tuple[int, ...] = (),
                         env: dict | None = None, during=None) -> tuple[str, int | None]:
    """Bound spawn/read/TERM/KILL/reap by one deadline; retain parent EX/SH.

    A new process group includes Chrome descendants. No child may reacquire
    admission. A textual cycle ID is deliberately absent from this contract.
    """
    if not 0 < budget_seconds <= 3600:
        return '', None
    root = Path(runtime_dir).resolve()
    owner = require_heavy_owner(root)
    assert owner.fd is not None and owner._maintenance is not None and owner._maintenance.fd is not None
    fds = (owner.fd, owner._maintenance.fd)
    lock_proof(fds[0], root / '.business-data-heavy-admission.lock', mode='WRITE', parent_pid=os.getpid())
    lock_proof(fds[1], root / '.business-data-procedure-admission.lock', mode='READ', parent_pid=os.getpid())
    argv = [*command, '--runtime-dir', str(root), '--heavy-fd', str(fds[0]), '--maintenance-fd', str(fds[1])]
    deadline = time.monotonic() + budget_seconds
    cleanup = min(30.0, budget_seconds * .2)
    kill_reserve = min(1.0, budget_seconds * .1)
    child = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE if input_payload is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                             pass_fds=(*extra_fds, *fds), start_new_session=True)
    output = ''
    timed_out = False
    def terminate_group(sig):
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass
    try:
        if during is not None:
            during()  # Overlap the admitted buyer read with the isolated guest process.
        try:
            output, _ = child.communicate(json.dumps(input_payload) if input_payload is not None else None,
                                          timeout=max(.001, deadline - time.monotonic() - cleanup))
        except subprocess.TimeoutExpired:
            timed_out = True
            terminate_group(signal.SIGTERM)
            try:
                output, _ = child.communicate(timeout=max(.001, deadline - time.monotonic() - kill_reserve))
            except subprocess.TimeoutExpired as error:
                output = error.stdout or ''
                terminate_group(signal.SIGKILL)
                child.communicate(timeout=max(.001, deadline - time.monotonic()))
    finally:
        # Also reap descendants after an unexpectedly successful supervisor exit.
        terminate_group(signal.SIGKILL)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=1)
        if child.stdout is not None:
            child.stdout.close()
        if child.stdin is not None:
            child.stdin.close()
    if isinstance(output, bytes):
        output = output.decode('utf-8', 'replace')
    return output, (75 if timed_out and child.returncode == 0 else child.returncode)


def read_cycle_context(*, runtime_dir: Path, budget_seconds: float) -> dict[str, str]:
    """Status may query systemd or wait on auth writes; bound it like Chrome."""
    empty = {'auth_run_reference': '', 'profile_reference': ''}
    if budget_seconds <= 0:
        return empty
    command = [sys.executable, str(Path(__file__).resolve()), 'cycle-context']
    try:
        output, code = run_inherited_reader(runtime_dir, command, budget_seconds=budget_seconds)
        value = json.loads(output) if code == 0 else empty
        refs = {key: str(value.get(key) or '')[:100] for key in empty}
        if value.get("confirmed_run") == refs["auth_run_reference"] and refs["auth_run_reference"]:
            refs["confirmed_run"] = refs["auth_run_reference"]
        return refs
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return empty


def _managed_cycle_read(nm_ids: list[int], *, runtime_dir: Path, budget_seconds: float) -> list[dict[str, Any]]:
    """The parent performs no browser/session/user/cleanup preflight at all."""
    if require_heavy_owner(runtime_dir).operation != 'cycle':
        raise RuntimeError('managed reader requires the actual cycle owner')
    command = [sys.executable, str(Path(__file__).resolve()), 'cycle-read',
               '--nm-ids', ','.join(map(str, nm_ids)), '--budget-seconds', str(max(.001, budget_seconds * .75))]
    try:
        output, code = run_inherited_reader(runtime_dir, command, budget_seconds=budget_seconds)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        output, code = '', None
    rows = _parse_batch_lines(output, nm_ids)
    invalid_context = None
    final_context = None
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict) and event.get('event') == 'cycle_context_final':
            final_context = event
        if isinstance(event, dict) and event.get('event') == 'cycle_context_changed':
            invalid_context = {key: str(event.get(key) or '')[:100] for key in ('auth_run_reference', 'profile_reference')}
    if final_context is None and any(row.get('status') == 'observed' for row in rows.values()):
        invalid_context = {'auth_run_reference': '', 'profile_reference': ''}
    if invalid_context is not None:
        # Buffered prices are not accepted before the whole child reports its
        # generation unchanged. Never relabel an earlier successful A price B.
        for row in rows.values():
            row.update(status='price_unavailable', reason='buyer_profile_generation_changed',
                       authenticated_session_proof=False, wallet_price=None, normal_price=None,
                       card_attempted=False, **invalid_context)
    lifecycle = 'clean' if code == 0 else 'interrupted' if code == 75 else 'cleanup_failed'
    return [dict(rows.get(nm, dict(_unknown(nm, 'authenticated_price_batch_incomplete'),
                                  auth_run_reference='', profile_reference='')),
                 reader_lifecycle_status=lifecycle) for nm in nm_ids]


def _generation_without_probe():
    """Exact local generation only; never run systemd or modify auth state."""
    status = auth._read()
    value = runtime.PROFILE.stat()
    return {'auth_run_reference': str(status.get('run_id') or '')[:100],
            'profile_reference': hashlib.sha256(f'{value.st_dev}:{value.st_ino}'.encode()).hexdigest()[:24]}


def _read_cycle_in_runner(nm_ids: list[int], *, runtime_dir: Path, budget_seconds: float, access_only=False) -> None:
    """One bounded child owns preflight, profile lock, UID drop and cleanup.

    Its native inherited heavy/procedure descriptions were authenticated by
    main before entry. UID drops in this same process, so no second authority
    or synthetic owner is required. Parent termination kills this entire group.
    """
    def emit_unavailable(reason):
        refs = current_context_references()
        for nm in nm_ids:
            print(json.dumps({**_unknown(nm, reason), **refs}), flush=True)
    if os.geteuid() != 0:
        raise RuntimeError('cycle reader preflight requires privileged child')
    started = time.monotonic()
    with runtime.profile_operation_lock():
        with auth._shared_start_lock():
            current_auth = auth.raw_status()
            if current_auth.get('status') == 'awaiting_human':
                emit_unavailable('buyer_recovery_in_progress')
                return
            if current_auth.get('running') or legacy.read_recovery_status(legacy.load_recovery_config_from_env(), with_probe=False).get('running'):
                emit_unavailable('buyer_session_automation_busy')
                return
            runtime.ensure_runner_idle()
        if runtime._available(Path('/')) < runtime._root_reserve():
            emit_unavailable('buyer_chrome_storage_reserve')
            return
        marker = runtime.RUNTIME / '.package-sha256'
        if (not runtime.CHROME.is_file() or not os.access(runtime.CHROME, os.X_OK)
                or not marker.is_file() or marker.read_text() != runtime.PACKAGE_SHA256):
            emit_unavailable('buyer_chrome_runtime_not_prepared')
            return
        refs = current_context_references()
        user = pwd.getpwnam(runtime.USER)
        left = budget_seconds - (time.monotonic() - started)
        if left <= 0:
            emit_unavailable('authenticated_price_batch_budget_exhausted')
            return
        os.setgroups([])
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)
        def verify_generation(*, final=False):
            try:
                actual = _generation_without_probe()
            except (OSError, RuntimeError, ValueError):
                actual = {'auth_run_reference': '', 'profile_reference': ''}
            if actual != refs:
                print(json.dumps({'event': 'cycle_context_changed', **actual}), flush=True)
            if final:
                print(json.dumps({'event': 'cycle_context_final', **actual}), flush=True)
            return actual
        def emit(row):
            actual = verify_generation()
            if actual != refs:
                row = dict(row, status='price_unavailable', reason='buyer_profile_generation_changed',
                           authenticated_session_proof=False, wallet_price=None, normal_price=None,
                           card_attempted=False)
            print(json.dumps({**row, **(actual if actual != refs else refs)}, separators=(',', ':')), flush=True)
        from packages.application.wb_login import chrome_scope
        try:
            with chrome_scope(runtime_dir, refs):
                if access_only:
                    emit(_read_in_runner(nm_ids[0], access_only=True))
                else:
                    _read_batch_in_runner(nm_ids, budget_seconds=left, on_result=emit)
        finally:
            verify_generation(final=True)


def read_cycle_seller(nm_ids, *, business_date, runtime_dir, budget_seconds):
    command = [sys.executable, str(ROOT / 'apps/wb_buyer_cycle_seller_reader.py')]
    output, code = run_inherited_reader(runtime_dir, command, budget_seconds=budget_seconds,
        input_payload={'nm_ids': nm_ids, 'business_date': business_date, 'timeout_seconds': min(10, budget_seconds)})
    return json.loads(output) if code == 0 else {}


def read_price(nm_id: int, *, runtime_dir: Path | None = None) -> dict[str, Any]:
    if os.geteuid() != 0:
        return _unknown(nm_id, "authenticated_price_probe_failed")
    root = _collection_runtime(runtime_dir)
    try:
        with heavy_admitted(root, operation="buyer-authenticated-collect") as owner:
            from packages.application.wb_buyer_cycle_stage import legacy_refusal
            if legacy_refusal(root) and owner.operation != 'cycle':
                return _unknown(nm_id, 'cycle_managed')
            return _read_price(nm_id, runtime_dir=root)
    except HeavyAdmissionBusy:
        return _unknown(nm_id, "heavy_producer_running")
    except (OSError, RuntimeError, ValueError):
        return _unknown(nm_id, "authenticated_price_probe_failed")


def read_access(*, runtime_dir: Path) -> dict[str, Any]:
    """One prepared reader under the existing heavy owner. No product page or installation."""
    root = _collection_runtime(runtime_dir)
    command = [sys.executable, str(Path(__file__).resolve()), "check-login", "--nm-ids", "1",
               "--budget-seconds", "40"]
    try:
        with heavy_admitted(root, operation="buyer-authenticated-collect"):
            output, code = run_inherited_reader(root, command, budget_seconds=55)
            events = [json.loads(line) for line in output.splitlines() if line]
            row = next((item for item in events if item.get("nm_id") == 1), {})
            if row.get("reason") in {"buyer_recovery_in_progress", "buyer_session_automation_busy"}:
                return _unknown(1, "buyer_session_automation_busy")
            if code == 0 and row and not any(e.get("event") == "cycle_context_changed" for e in events):
                if (row.get("status") != "access_confirmed" or
                        any(e.get("event") == "cycle_context_final" for e in events)):
                    return row
    except HeavyAdmissionBusy:
        return _unknown(1, "heavy_producer_running")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        pass
    return _unknown(1, "buyer_session_probe_failed")


def _read_price(nm_id: int, *, runtime_dir: Path, access_only: bool = False) -> dict[str, Any]:
    """Synchronous, single-flight call from the existing application contract."""
    if os.geteuid() != 0:
        return _unknown(nm_id, "authenticated_price_probe_failed")
    try:
        with runtime.profile_operation_lock() as guard_fd:
            with auth._shared_start_lock():
                if auth.raw_status().get("running") or legacy.read_recovery_status(legacy.load_recovery_config_from_env(), with_probe=False).get("running"):
                    return _unknown(nm_id, "buyer_session_automation_busy")
                runtime.ensure_runner_idle()
            if runtime._available(Path("/")) < runtime._root_reserve():
                return _unknown(nm_id, "buyer_chrome_storage_reserve")
            runtime.ensure_runtime()
            user = pwd.getpwnam(runtime.USER)
            command = ["setpriv", "--reuid", str(user.pw_uid), "--regid", str(user.pw_gid), "--clear-groups",
                       sys.executable, str(Path(__file__).resolve()), "access" if access_only else "read", "--nm-id", str(nm_id)]
            fds = _reader_fds(guard_fd, runtime_dir)
            command.extend(["--runtime-dir", str(runtime_dir.resolve()), "--heavy-fd", str(fds[1]),
                            "--maintenance-fd", str(fds[2])])
            try:
                child = subprocess.run(command, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1"},
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=105, check=True,
                                       pass_fds=fds)
                value = json.loads(child.stdout)
                return value if isinstance(value, dict) else _unknown(nm_id)
            except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
                return _unknown(nm_id, "authenticated_price_probe_failed")
    except BlockingIOError:
        return _unknown(nm_id, "buyer_session_automation_busy")
    except (OSError, RuntimeError, ValueError):
        return _unknown(nm_id, "authenticated_price_probe_failed")


def read_prices(nm_ids: list[int], *, runtime_dir: Path | None = None, budget_seconds: float | None = None) -> list[dict[str, Any]]:
    """Admit every parent collection path, including direct application calls."""
    if not 1 <= len(nm_ids) <= 40 or len(set(nm_ids)) != len(nm_ids) or any(not 0 < item < 1_000_000_000_000 for item in nm_ids):
        raise ValueError("buyer price batch requires 1..40 distinct nm_ids")
    if budget_seconds is not None:
        return _managed_cycle_read(nm_ids, runtime_dir=_collection_runtime(runtime_dir), budget_seconds=budget_seconds)
    def unavailable(reason: str) -> list[dict[str, Any]]:
        references = current_context_references()
        return [{**_unknown(nm_id, reason), **references} for nm_id in nm_ids]
    if os.geteuid() != 0:
        return unavailable("authenticated_price_probe_failed")
    root = _collection_runtime(runtime_dir)
    try:
        with heavy_admitted(root, operation="buyer-authenticated-collect") as owner:
            from packages.application.wb_buyer_cycle_stage import legacy_refusal
            if legacy_refusal(root) and owner.operation != 'cycle':
                return unavailable('cycle_managed')
            return _read_prices(nm_ids, runtime_dir=root, budget_seconds=budget_seconds)
    except HeavyAdmissionBusy:
        return unavailable("heavy_producer_running")
    except (OSError, RuntimeError, ValueError):
        return unavailable("authenticated_price_probe_failed")


def _read_prices(nm_ids: list[int], *, runtime_dir: Path, budget_seconds: float | None = None) -> list[dict[str, Any]]:
    """Read a bounded batch while holding the durable profile lock throughout."""
    if not 1 <= len(nm_ids) <= 40 or len(set(nm_ids)) != len(nm_ids) or any(not 0 < item < 1_000_000_000_000 for item in nm_ids):
        raise ValueError("buyer price batch requires 1..40 distinct nm_ids")
    if budget_seconds is not None:
        return _managed_cycle_read(nm_ids, runtime_dir=runtime_dir, budget_seconds=budget_seconds)
    def unavailable(reason: str) -> list[dict[str, Any]]:
        references = current_context_references()
        return [{**_unknown(nm_id, reason), **references} for nm_id in nm_ids]
    if os.geteuid() != 0:
        return unavailable("authenticated_price_probe_failed")
    entered_at = time.monotonic()
    try:
        with runtime.profile_operation_lock() as guard_fd:
            with auth._shared_start_lock():
                current_auth = auth.raw_status()
                if current_auth.get('status') == 'awaiting_human':
                    return unavailable('buyer_human_login_required')
                if current_auth.get("running") or legacy.read_recovery_status(legacy.load_recovery_config_from_env(), with_probe=False).get("running"):
                    return unavailable("buyer_session_automation_busy")
                runtime.ensure_runner_idle()
            if runtime._available(Path("/")) < runtime._root_reserve():
                return unavailable("buyer_chrome_storage_reserve")
            if budget_seconds is None:
                runtime.ensure_runtime()
            else:
                # Provisioning/RAM extraction is an explicit operation outside
                # the source budget, never an unbounded installation in a cycle.
                marker = runtime.RUNTIME / '.package-sha256'
                if (not runtime.CHROME.is_file() or not os.access(runtime.CHROME, os.X_OK)
                        or not marker.is_file() or marker.read_text() != runtime.PACKAGE_SHA256):
                    return unavailable('buyer_chrome_runtime_not_prepared')
            user = pwd.getpwnam(runtime.USER)
            command = ["setpriv", "--reuid", str(user.pw_uid), "--regid", str(user.pw_gid), "--clear-groups",
                       sys.executable, str(Path(__file__).resolve()), "read-batch", "--nm-ids", ",".join(map(str, nm_ids))]
            output: str | bytes = ""
            child_returncode: int | None = None
            try:
                if budget_seconds is None:
                    allowed = 485.0
                else:
                    allowed = max(0.0, budget_seconds - (time.monotonic() - entered_at))
                command.extend(['--budget-seconds', str(max(.001, allowed * .8))])
                output, child_returncode = run_inherited_reader(runtime_dir, command,
                    budget_seconds=allowed, extra_fds=(guard_fd,),
                    env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1"})
            except (OSError, subprocess.SubprocessError):
                output = ""
            # A failed child may already have measured useful rows.  Preserve
            # those rows and mark only the unmeasured remainder unavailable.
            rows = _parse_batch_lines(output, nm_ids)
            lifecycle = "clean" if child_returncode == 0 else "interrupted" if child_returncode == 75 else "cleanup_failed"
            try:
                runtime.ensure_runner_idle()
            except (OSError, RuntimeError):
                lifecycle = "resource_busy"
            try:
                stat = runtime.PROFILE.stat()
                profile_reference = hashlib.sha256(f"{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()[:24]
            except OSError:
                profile_reference = ""
                lifecycle = "resource_busy"
            status = auth.raw_status()
            auth_run_reference = str(status.get("run_id") or "") if status.get("status") == "completed" and status.get("login_confirmed") else ""
            result = []
            for nm_id in nm_ids:
                row = rows.get(nm_id, _unknown(nm_id, "authenticated_price_batch_incomplete"))
                row.update(profile_reference=profile_reference, auth_run_reference=auth_run_reference,
                           reader_lifecycle_status=lifecycle)
                result.append(row)
            return result
    except BlockingIOError:
        return unavailable("buyer_session_automation_busy")
    except (OSError, RuntimeError, ValueError):
        return unavailable("authenticated_price_probe_failed")


def current_context_references() -> dict[str, str]:
    """Opaque login/profile generation, including early failed reader admission."""
    try:
        status = auth.raw_status()
        auth_run_reference = str(status.get("run_id") or "")[:100]
    except (OSError, RuntimeError, ValueError):
        auth_run_reference = ""
    try:
        stat = runtime.PROFILE.stat()
        profile_reference = hashlib.sha256(f"{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()[:24]
    except OSError:
        profile_reference = ""
    return {"auth_run_reference": auth_run_reference, "profile_reference": profile_reference}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("read", "access", "read-batch", "cycle-read", "cycle-context", "check-login", "cycle-guest"))
    parser.add_argument("--guest-home", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--nm-id", type=int)
    parser.add_argument("--nm-ids", default="")
    parser.add_argument("--budget-seconds", type=float, default=300)
    parser.add_argument("--runtime-dir", type=Path, required=True, help=argparse.SUPPRESS)
    parser.add_argument("--heavy-fd", type=int, required=True, help=argparse.SUPPRESS)
    parser.add_argument("--maintenance-fd", type=int, required=True, help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    # This child runs under the dedicated unprivileged UID and cannot acquire
    # the root-owned locks itself. The exact inherited open descriptions must
    # prove its parent's EX heavy and SH maintenance locks; raw CLI is closed.
    _runner_lock_proof(arguments.heavy_fd, arguments.maintenance_fd, arguments.runtime_dir)
    if arguments.command == 'cycle-context':
        refs = current_context_references()
        status = auth.raw_status()
        if status.get("status") == "completed" and status.get("login_confirmed") is True:
            refs["confirmed_run"] = status.get("run_id")
        print(json.dumps(refs))
        return
    from packages.application.wb_login import chrome_scope
    if arguments.command in {"read", "access"}:
        if arguments.nm_id is None:
            parser.error("--nm-id is required for read")
        try:
            with chrome_scope(arguments.runtime_dir):
                result: Any = _read_in_runner(arguments.nm_id, access_only=arguments.command == "access")
        except Exception:
            result = _unknown(arguments.nm_id, "authenticated_price_probe_failed")
    else:
        try:
            nm_ids = [int(item) for item in arguments.nm_ids.split(",") if item]
        except ValueError:
            parser.error("--nm-ids must be comma-separated positive integers")
        try:
            def interrupt_batch(_signum: int, _frame: Any) -> None:
                raise BatchInterrupted()
            signal.signal(signal.SIGTERM, interrupt_batch)
            if arguments.command == "cycle-guest":
                from packages.application.sheet_vitrina_v1_cycle_guest_chrome import run_guest
                run_guest(nm_ids, arguments.budget_seconds, arguments.guest_home)
                return
            if arguments.command in {'cycle-read', 'check-login'}:
                try:
                    _read_cycle_in_runner(nm_ids, runtime_dir=arguments.runtime_dir, budget_seconds=arguments.budget_seconds,
                                          access_only=arguments.command == 'check-login')
                except BlockingIOError:
                    if arguments.command != 'check-login':
                        raise
                    print(json.dumps(_unknown(1, 'buyer_session_automation_busy')))
            else:
                with chrome_scope(arguments.runtime_dir):
                    _read_batch_in_runner(nm_ids, budget_seconds=arguments.budget_seconds, on_result=lambda row: print(json.dumps(row, separators=(",", ":")), flush=True))
        except BatchInterrupted:
            raise SystemExit(75)  # Gracefully unwound through staged cleanup.
        except Exception:
            raise SystemExit(1)
        return
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    from packages.procedure_journal import cli_scope

    with cli_scope("wb_buyer_chrome_price"):
        main()
