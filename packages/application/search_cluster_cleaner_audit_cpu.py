"""Acquire conservative CPU headroom outside shared SQLite transactions.

Observe every finite cgroup-v2 ancestor, including inherited limits when a leaf
has no local CPU controller. Cheap writes reuse observed credit; large writes
observe a fresh period. This does not reserve future CPU against other workers.
"""
from __future__ import annotations

from pathlib import Path
import sys
import time


class AuditCpuWait(RuntimeError):
    code = "audit_cpu_wait"


_CREDIT = {}
_ROOT = Path("/sys/fs/cgroup")


def _current():
    if sys.platform != "linux":
        return None
    try:
        # A missing cpu.max is meaningful only on a verified v2 mount. Its real
        # hierarchy root normally lacks cpu.max; this alone is not an I/O error.
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
        if not any(
            line.split(" - ", 1)[1].split()[0] == "cgroup2"
            and line.split(" - ", 1)[0].split()[4] == str(_ROOT)
            for line in mounts if " - " in line
        ):
            raise AuditCpuWait("Cannot verify the cgroup-v2 CPU hierarchy")
        group = next(
            line.split(":", 2)[2]
            for line in Path("/proc/self/cgroup").read_text().splitlines()
            if line.startswith("0::")
        )
        if ".." in Path(group).parts:
            raise AuditCpuWait("Cannot resolve the cgroup CPU hierarchy")
        directory = _ROOT / group.lstrip("/")
        _ROOT.joinpath("cgroup.controllers").read_text()
        limits = []
        while True:
            # Distinguish a disappeared group from an existing group without a
            # delegated CPU controller. Do not turn EACCES/EIO into unlimited.
            directory.stat()
            try:
                raw = (directory / "cpu.max").read_text()
            except FileNotFoundError:
                if directory != _ROOT:
                    enabled = (directory.parent / "cgroup.subtree_control").read_text().split()
                    if "cpu" in enabled:
                        raise AuditCpuWait("An enabled cgroup CPU control is missing")
                raw = "max 100000"
            quota, period = raw.split()
            if quota != "max":
                quota, period = int(quota), int(period)
                if quota <= 0 or period <= 0:
                    raise AuditCpuWait("Invalid cgroup CPU quota")
                stat = dict(line.split() for line in (directory / "cpu.stat").read_text().splitlines())
                limits.append((directory, quota, period, int(stat["nr_periods"]), int(stat["usage_usec"])))
            if directory == _ROOT:
                break
            directory = directory.parent
        return tuple(limits) or None
    except (OSError, ValueError, KeyError, StopIteration, IndexError) as exc:
        raise AuditCpuWait("Cannot inspect the Linux cgroup CPU window") from exc


def recover(item_count=0, *, body_bytes=0):
    current = _current()
    if current is None:
        return 0.0
    keys = {row[:3] for row in current}
    risky = item_count >= 128 or body_bytes >= 32 * 1024
    seen = set()
    previous = {row[:3]: row for row in current}
    began = time.monotonic()
    deadline = began + 2 * max(row[2] for row in current) / 1_000_000 + 0.05
    while True:
        ready = True
        for row in current:
            key, quota, used = row[:3], row[1], row[4]
            baseline = _CREDIT.get(key)
            reserve = min(200_000 if risky else 75_000, quota * 3 // 4)
            if (baseline is None or not 0 <= used - baseline < quota - reserve
                    or risky and key not in seen):
                ready = False
                break
        if ready:
            return (time.monotonic() - began) * 1000
        if time.monotonic() >= deadline:
            raise AuditCpuWait("CPU quota windows did not replenish before audit publication")
        time.sleep(0.005)
        current = _current()
        if current is None or {row[:3] for row in current} != keys:
            raise AuditCpuWait("CPU cgroup changed before audit publication")
        for row in current:
            key = row[:3]
            old = previous[key]
            if row[3] != old[3]:
                # Count work on both sides of the boundary against our credit.
                # Never use an arbitrary current sample as a fresh baseline.
                _CREDIT[key] = old[4]
                seen.add(key)
            previous[key] = row
