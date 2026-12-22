"""Isolated Chrome reader for the scheduled guest stage. No user accounts or login probes."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import pwd
import signal
import subprocess
import sys
import tempfile
import time


DOCUMENT_STATUS = "performance.getEntriesByType('navigation')[0]?.responseStatus || 0"


# Only retain a public delivery-zone number. Never pass navigation URLs, address
# labels, headers or the browser profile across the reader boundary.
ZONE = r"""(() => {
  const zones = new Set();
  for (const item of performance.getEntriesByType("resource")) {
    try {
      const u = new URL(item.name);
      if (!/(^|\.)(wildberries\.ru|wb\.ru)$/.test(u.hostname)) continue;
      const dest = u.searchParams.get("dest");
      if (dest && /^-?\d{1,14}$/.test(dest)) zones.add(dest);
    } catch {}
  }
  return zones.size === 1 ? [...zones][0] : "";
})()"""


def zone(pipe, session):
    from apps.wb_buyer_chrome_price import _evaluate
    try:
        value = _evaluate(pipe, session, ZONE)
        if isinstance(value, str) and value.removeprefix("-").isdigit() and len(value) <= 15:
            return value
    except Exception:
        pass  # An unknown zone precludes a pair, not a labelled price.
    return ""


def read_card(pipe, nm, deadline):
    from apps import wb_buyer_chrome_price as price
    url = f"https://www.wildberries.ru/catalog/{nm}/detail.aspx"
    target = pipe.call("Target.createTarget", {"url": url})["targetId"]
    try:
        session = pipe.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        previous = None
        while time.monotonic() < deadline:
            time.sleep(.45)
            if price._product_target(pipe, nm) != target:
                continue
            # A new guest session can start with a temporary document before
            # WB loads the actual card. Let the browser finish navigating.
            try:
                status = price._evaluate(pipe, session, DOCUMENT_STATUS)
            except RuntimeError:
                status = None  # Navigation replaced the execution context.
            if status in (401, 403, 429):
                return dict(nm_id=nm, status="price_unavailable")
            if status != 200:
                previous = None
                continue
            _, value = price._labelled_prices(price._evaluate(pipe, session, price.PRICE_DETAIL))
            if value is None:
                price._evaluate(pipe, session, price.OPEN_DETAIL)
            elif value == previous:
                delivery = zone(pipe, session)
                if price._product_target(pipe, nm) == target:
                    return dict(nm_id=nm, normal_price=value, zone=delivery, status="observed",
                                measured_at=datetime.now(timezone.utc).isoformat())
            previous = value
        return dict(nm_id=nm, status="price_unavailable")
    finally:
        pipe.call("Target.closeTarget", {"targetId": target})


def _open_browser(home, pipe, chrome, env):
    # The buyer owns :98. xvfb-run allocates a different display and creates
    # its own Xauthority inside this guest's temporary directory. Keep the
    # wrapper and its children in the reader's bounded process group.
    return subprocess.Popen([
        "/usr/bin/xvfb-run", "-a", "-n", "114", "-s", "-screen 0 1600x900x24 -nolisten tcp",
        "/bin/bash", "-c",
        'exec 3<>"$1"; exec 4<>"$2"; shift 2; exec "$@"',
        "guest", str(pipe.input), str(pipe.output), str(chrome), "--remote-debugging-pipe",
        f"--user-data-dir={home}/profile", "--window-size=1600,900", "--lang=ru-RU",
        "--no-first-run", "--no-default-browser-check", "--disk-cache-size=16777216", "about:blank",
    ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)


def _close_browser(process, pipe):
    # The direct child is now xvfb-run. Shut Chrome down first so the wrapper
    # can reap Xvfb and remove the display lock on a normal exit.
    if process is None or process.poll() is not None:
        return
    try:
        pipe.call("Browser.close", timeout=1)
    except (OSError, RuntimeError, ValueError):
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=.5)


def run_guest(ids, budget, home):
    """Called only after verifying both inherited locks. Never use the buyer UID."""
    # Load the shared parser before losing read access to the installation.
    from apps import wb_buyer_chrome_price as price
    from apps import wb_buyer_chrome_runtime as runtime, wb_buyer_chrome_auth as auth
    if not price.PRICE_DETAIL or os.geteuid() != 0 or not (0 < budget <= 300 and 0 < len(ids) <= 40 and all(0 < n < 10**12 for n in ids)):
        raise RuntimeError("invalid guest batch")
    if (not runtime.CHROME.is_file() or (runtime.RUNTIME / ".package-sha256").read_text() != runtime.PACKAGE_SHA256
            or runtime._mem_available() < 1024**3 or runtime._available(Path("/dev/shm")) < 256 * 1024**2):
        raise RuntimeError("guest Chrome unavailable")
    user = pwd.getpwnam("nobody")
    if not user.pw_uid or user.pw_uid == pwd.getpwnam(runtime.USER).pw_uid:
        raise RuntimeError("guest UID unavailable")
    # Parent creates a new empty 0700 tmpfs directory and owns its cleanup,
    # including timeout/SIGKILL. No keyring, session import, persistent cookies or TCP listener.
    if (home.parent != Path("/dev/shm") or not home.name.startswith("wb-guest-") or home.is_symlink()
            or home.stat().st_uid != 0 or any(home.iterdir())):
        raise RuntimeError("invalid guest directory")
    os.chown(home, user.pw_uid, user.pw_gid)
    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    os.chdir(home)
    os.umask(0o077)
    env = dict(HOME=str(home), TMPDIR=str(home), XDG_CONFIG_HOME=str(home), XDG_CACHE_HOME=str(home),
               PATH="/usr/bin:/bin", LANG="ru_RU.UTF-8", CHROME_DEVEL_SANDBOX=str(runtime.SANDBOX))
    deadline = time.monotonic() + budget
    signal.setitimer(signal.ITIMER_REAL, budget + 4)
    pipe = auth.ChromePipe(Path(tempfile.mkdtemp(dir=home)))
    chrome = None
    try:
        chrome = _open_browser(home, pipe, runtime.CHROME, env)
        pipe.connect()
        pipe.call("Browser.getVersion")
        for nm in ids:
            if time.monotonic() >= deadline:
                break
            try:
                row = read_card(pipe, nm, min(deadline, time.monotonic() + 12))
            except Exception:
                row = dict(nm_id=nm, status="card_failed")
            print(json.dumps(row, separators=(",", ":")), flush=True)
    finally:
        try:
            _close_browser(chrome, pipe)
        finally:
            pipe.close()


def read(ids, *, root, budget, during):
    from apps import wb_buyer_chrome_price as price
    from packages.application.business_data_heavy_admission import require_heavy_owner
    if require_heavy_owner(root).operation != "cycle" or budget < 4:
        return {}
    with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="wb-guest-") as home:
        command = [sys.executable, str(Path(price.__file__).resolve()), "cycle-guest", "--guest-home", home,
                   "--nm-ids", ",".join(map(str, ids)), "--budget-seconds", str(min(250, budget * .8))]
        output, _ = price.run_inherited_reader(root, command, budget_seconds=min(290, budget), during=during)
    return price._parse_batch_lines(output, ids)
