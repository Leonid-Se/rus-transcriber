"""CPU limits for one process; unknown Linux cgroup quotas use a conservative budget."""
import os
from pathlib import Path, PurePosixPath
import sys


def _unescape_mount(value):
    for encoded, decoded in ((r"\040", " "), (r"\011", "\t"), (r"\012", "\n"), (r"\134", "\\")):
        value = value.replace(encoded, decoded)
    return value


def _cgroup2_location(cgroup_text, mountinfo_text):
    group = None
    for line in cgroup_text.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[0] == "0" and parts[1] == "":
            group = PurePosixPath(parts[2])
            break
    if group is None or not group.is_absolute() or ".." in group.parts:
        return None
    for line in mountinfo_text.splitlines():
        left, separator, right = line.partition(" - ")
        fields = left.split()
        if not separator or len(fields) < 5 or right.split()[:1] != ["cgroup2"]:
            continue
        root = PurePosixPath(_unescape_mount(fields[3]))
        mount = Path(_unescape_mount(fields[4]))
        try:
            relative = group.relative_to(root)
        except ValueError:
            continue
        return mount, mount.joinpath(*relative.parts)
    return None


def _quota_from_tree(mount, current):
    limits = []
    while True:
        try:
            quota, period = (current / "cpu.max").read_text(encoding="ascii").split()
            period = int(period)
            if period <= 0:
                raise ValueError("invalid period")
            if quota != "max":
                quota = int(quota)
                if quota <= 0:
                    raise ValueError("invalid quota")
                limits.append(max(1, quota // period))
        except (OSError, ValueError):
            return None, False
        if current == mount:
            return (min(limits) if limits else None), True
        if mount not in current.parents:
            return None, False
        current = current.parent


def cpu_budget():
    """Return affinity, quota, effective count and whether the cgroup quota was checked."""
    try:
        count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
    except OSError:
        count = None
    if count is None:
        count = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    count = max(1, int(count))
    if sys.platform != "linux":
        return {"affinity": count, "quota": None, "effective": count, "quota_checked": False}
    try:
        groups = Path("/proc/self/cgroup").read_text(encoding="utf-8")
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        location = _cgroup2_location(groups, mounts)
        quota, checked = _quota_from_tree(*location) if location else (None, False)
    except (OSError, ValueError):
        quota, checked = None, False
    effective = min(count, quota) if quota is not None else (count if checked else 1)
    return {"affinity": count, "quota": quota, "effective": effective, "quota_checked": checked}


def threads_per_job(slots, percent=85):
    slots = max(1, int(slots or 1))
    if type(percent) is not int or not 1 <= percent <= 100:
        raise ValueError("cpu_budget_percent must be an integer from 1 to 100")
    budget = max(1, cpu_budget()["effective"] * percent // 100)
    return max(1, budget // slots)


def _memory_from_tree(mount, current):
    """Return tightest visible cgroup memory ceiling/headroom and whether it was checked."""
    limits, available = [], []
    while True:
        try:
            raw = (current / "memory.max").read_text(encoding="ascii").strip()
            if raw != "max":
                limit = int(raw)
                used = int((current / "memory.current").read_text(encoding="ascii").strip())
                if limit < 0 or used < 0:
                    raise ValueError("invalid memory limit")
                limits.append(limit)
                available.append(max(0, limit - used))
        except (OSError, ValueError):
            return None, None, False
        if current == mount:
            return (min(limits) if limits else None, min(available) if available else None, True)
        if mount not in current.parents:
            return None, None, False
        current = current.parent


def memory_budget():
    """Host and cgroup memory headroom; unknown cgroup information stays unknown."""
    total = available = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            name, _, value = line.partition(":")
            parts = value.split()
            if name in ("MemTotal", "MemAvailable") and len(parts) == 2 and parts[1] == "kB":
                amount = int(parts[0]) * 1024
                if name == "MemTotal":
                    total = amount
                else:
                    available = amount
    except (OSError, ValueError):
        pass
    limit = remaining = None
    checked = False
    try:
        groups = Path("/proc/self/cgroup").read_text(encoding="utf-8")
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        location = _cgroup2_location(groups, mounts)
        if location:
            limit, remaining, checked = _memory_from_tree(*location)
    except (OSError, ValueError):
        pass
    effective = None if not checked else min(available, remaining) if available is not None and remaining is not None else available
    return {"host_total_bytes": total, "host_available_bytes": available, "cgroup_limit_bytes": limit,
            "cgroup_available_bytes": remaining, "effective_available_bytes": effective, "quota_checked": checked}
