"""Acquire CPU headroom outside SQLite without changing the service's quota.

Large writes wait for a newly observed Linux cgroup period. Cheap writes reuse
conservative credit from that observation. Future competing CPU is not reserved;
the actual SQLite deadline and measured commit/rollback duration still apply.
"""
from __future__ import annotations

from pathlib import Path
import sys
import time


class AuditCpuWait(RuntimeError):
    code = "audit_cpu_wait"


# Baseline usage is sampled BEFORE the observed period transition. This counts
# any work around the boundary against our credit instead of inventing credit.
_CREDIT = {}


def _current():
    if sys.platform != "linux":
        return None
    try:
        group = next(
            line.split(":", 2)[2]
            for line in Path("/proc/self/cgroup").read_text().splitlines()
            if line.startswith("0::")
        )
        directory = Path("/sys/fs/cgroup") / group.lstrip("/")
        quota, period = (directory / "cpu.max").read_text().split()
        if quota == "max":
            return None
        stat = dict(line.split() for line in (directory / "cpu.stat").read_text().splitlines())
        return directory, int(quota), int(period), int(stat["nr_periods"]), int(stat["usage_usec"])
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        raise AuditCpuWait("Cannot inspect the Linux cgroup CPU window") from exc


def _fresh(current):
    began = time.monotonic()
    directory, quota, period, previous, previous_usage = current
    key = (directory, quota, period)
    deadline = began + 2 * period / 1_000_000 + 0.05
    while time.monotonic() < deadline:
        time.sleep(0.005)
        current = _current()
        if current is None or current[:3] != key:
            raise AuditCpuWait("CPU cgroup changed before audit publication")
        if current[3] != previous:
            _CREDIT.clear()
            _CREDIT[key] = previous_usage
            return (time.monotonic() - began) * 1000
        previous_usage = current[4]
    raise AuditCpuWait("CPU quota window did not replenish before audit publication")


def recover(item_count=0, *, body_bytes=0):
    current = _current()
    if current is None:
        return 0.0
    directory, quota, period, _, used = current
    key = (directory, quota, period)
    baseline = _CREDIT.get(key)
    risky = item_count >= 128 or body_bytes >= 32 * 1024
    reserve = min(75_000, quota * 3 // 4)
    if not risky and baseline is not None and 0 <= used - baseline < quota - reserve:
        # A later period can only replenish credit. Keep the OLD baseline;
        # never pretend an arbitrary sample is the beginning of a new period.
        return 0.0
    return _fresh(current)
