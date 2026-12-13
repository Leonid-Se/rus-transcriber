"""Read-only primitives for an anchored Linux queue directory; no task dispatch."""
import ctypes
import errno
import os
from pathlib import Path, PurePosixPath
import stat
import sys

_LOCAL_TYPES = frozenset(('ext4', 'xfs', 'btrfs', 'tmpfs'))


def _fd_mount_id(fd):
    info = Path(f'/proc/self/fdinfo/{fd}').read_text(encoding='ascii')
    for line in info.splitlines():
        key, sep, value = line.partition(':')
        if sep and key == 'mnt_id':
            result = int(value.strip())
            if result > 0:
                return result
    raise ValueError('mount ID unavailable')


def _mount_type(mount_id, content):
    found = []
    for line in content.splitlines():
        left, sep, right = line.partition(' - ')
        fields, tail = left.split(), right.split()
        if not sep or len(fields) < 6 or len(tail) < 3:
            raise ValueError('invalid mountinfo')
        if fields[0] == str(mount_id):
            found.append(tail[0])
    if len(found) != 1 or found[0] not in _LOCAL_TYPES:
        raise ValueError('queue filesystem is not confirmed local')
    return found[0]


def open_queue(data, jobs):
    """Open jobs without following links and reject visible mount changes beneath data.

    Returned descriptor belongs to the caller. Mount information is limited to this
    process's namespace; callers must retain and use this descriptor for operations.
    """
    if sys.platform != 'linux':
        raise OSError('Linux required')
    data, jobs = PurePosixPath(data), PurePosixPath(jobs)
    if (not data.is_absolute() or not jobs.is_absolute() or '..' in data.parts or '..' in jobs.parts
            or data not in jobs.parents):
        raise ValueError('jobs must be inside an absolute data directory')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open('/', flags)
    try:
        data_id = None
        for index, part in enumerate(jobs.parts[1:], 1):
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            if index == len(data.parts) - 1:
                data_id = _fd_mount_id(fd)
                mountinfo = Path('/proc/self/mountinfo').read_text(encoding='utf-8')
                _mount_type(data_id, mountinfo)
            elif data_id is not None and _fd_mount_id(fd) != data_id:
                raise ValueError('mount boundary inside data directory')
        if data_id is None:
            raise ValueError('filesystem root cannot be data directory')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _validate_name(name):
    if not isinstance(name, str) or not name or name in ('.', '..') or '/' in name or chr(0) in name:
        raise ValueError('invalid queue filename')


def open_existing_file(directory_fd, name, *, append=False):
    """Open one ordinary single-link queue file without following links or truncating."""
    _validate_name(name)
    # O_PATH inspects the entry without opening a device or blocking on a FIFO.
    probe = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory_fd)
    try:
        info = os.fstat(probe)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('queue entry is not an ordinary single-link file')
        if _fd_mount_id(probe) != _fd_mount_id(directory_fd):
            raise ValueError('mount boundary inside queue directory')
        access = (os.O_WRONLY | os.O_APPEND) if append else os.O_RDONLY
        fd = os.open(f'/proc/self/fd/{probe}', access | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino, opened.st_nlink) != (info.st_dev, info.st_ino, 1):
                raise ValueError('queue entry changed while opening')
            return fd
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(probe)


def create_new_file(directory_fd, name, content):
    """Atomically publish a new file via O_TMPFILE; never replace an existing entry.

    Errors after the link may mean publication occurred; callers must inspect the
    existing entry rather than retry with different contents.
    """
    _validate_name(name)
    if not isinstance(content, bytes) or len(content) > 1024 * 1024:
        raise ValueError('invalid queue content')
    flags = os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC
    temp_fd = os.open('.', flags, 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(os.dup(temp_fd), 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        libc = ctypes.CDLL(None, use_errno=True)
        linkat = libc.linkat
        linkat.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
        linkat.restype = ctypes.c_int
        encoded = os.fsencode(name)
        result = linkat(temp_fd, b'', directory_fd, encoded, 0x1000)  # AT_EMPTY_PATH
        if result != 0 and ctypes.get_errno() in (errno.EPERM, errno.ENOENT, errno.EINVAL):
            source = os.fsencode(f'/proc/self/fd/{temp_fd}')
            result = linkat(-100, source, directory_fd, encoded, 0x400)  # AT_FDCWD, AT_SYMLINK_FOLLOW
        if result != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        os.fsync(directory_fd)
    finally:
        os.close(temp_fd)
