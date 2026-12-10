"""Conservative Linux mountinfo inspection; no application filesystem writes."""
import os
import re
import stat
from pathlib import Path, PurePosixPath

_LOCAL_TYPES = frozenset(("ext4", "xfs", "btrfs", "tmpfs"))
_ESCAPE = re.compile(r"\\([0-7]{3})")


def _unescape(value):
    return _ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)


def _parse_mounts(content):
    mounts = []
    for line in content.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
            if (separator < 6 or len(fields) < separator + 4
                    or not re.fullmatch(r"[0-9]+:[0-9]+", fields[2])):
                raise ValueError
            root = PurePosixPath(_unescape(fields[3]))
            mountpoint = PurePosixPath(_unescape(fields[4]))
            if not root.is_absolute() or not mountpoint.is_absolute():
                raise ValueError
            mounts.append((fields[2], root, mountpoint, fields[separator + 1]))
        except (ValueError, IndexError) as exc:
            raise ValueError("invalid mountinfo") from exc
    return mounts


def inspect_mounts(path, content):
    """Return the containing mount or reject a filesystem whose local status is unclear.

    Results describe only the mount namespace visible to this process; mounts hidden
    outside it are not identified.
    """
    path = PurePosixPath(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("absolute canonical path required")
    mounts = _parse_mounts(content)
    candidates = [m for m in mounts if path == m[2] or m[2] in path.parents]
    if not candidates:
        raise ValueError("mount for path is unknown")
    deepest = max(len(m[2].parts) for m in candidates)
    selected = [m for m in candidates if len(m[2].parts) == deepest]
    if len(selected) != 1:
        raise ValueError("stacked mounts are ambiguous")
    device, root, point, kind = selected[0]
    if kind not in _LOCAL_TYPES:
        raise ValueError("filesystem is not confirmed local: " + kind)
    if root != PurePosixPath("/") or sum(m[0] == device for m in mounts) != 1:
        raise ValueError("bind mount or shared device is not supported")
    return point


def validate_queue_mounts(data, jobs, content):
    """Reject visible mount transitions within jobs; visibility is limited to this namespace."""
    data, jobs = PurePosixPath(data), PurePosixPath(jobs)
    if not data.is_absolute() or not jobs.is_absolute() or data not in jobs.parents:
        raise ValueError("jobs must be inside data directory")
    data_mount = inspect_mounts(data, content)
    if inspect_mounts(jobs, content) != data_mount:
        raise ValueError("mount boundary between data and jobs")
    for _, _, mountpoint, _ in _parse_mounts(content):
        if mountpoint == jobs or jobs in mountpoint.parents:
            raise ValueError("mount boundary inside jobs")
    return data_mount


def validate_queue_directory(data, jobs):
    """Check a visible Linux queue directory without modifying it."""
    data, jobs = Path(data).absolute(), Path(jobs).absolute()
    if data not in jobs.parents:
        raise ValueError("jobs must be inside data directory")
    for path in (jobs, *jobs.parents):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("queue path has a link or non-directory component")
    mounts = Path('/proc/self/mountinfo').read_text(encoding='utf-8')
    validate_queue_mounts(str(data), str(jobs), mounts)
    def fail(error):
        raise error
    for folder, dirs, names in os.walk(jobs, followlinks=False, onerror=fail):
        for name in (*dirs, *names):
            path = Path(folder) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("link inside queue directory")
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise ValueError("unexpected object inside queue directory")
            if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise ValueError("hard link inside queue directory")
    return jobs
