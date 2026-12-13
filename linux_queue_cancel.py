"""Linux cancellation primitives; never signal an unverified process identity."""
import os
from pathlib import Path
import select
import signal
import time

import linux_processes


class CancellationError(RuntimeError):
    pass


def _signal(fd, signum):
    signal.pidfd_send_signal(fd, signum)


def _pidfd_exited(fd):
    """Only a readable pidfd proves its pinned process has exited."""
    watcher = select.poll()
    watcher.register(fd, select.POLLIN)
    return any(events & (select.POLLIN | select.POLLHUP) for _, events in watcher.poll(0))

def _process_token(pid):
    with (Path('/proc') / str(pid) / 'environ').open('rb') as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise CancellationError('process environment is too large to verify')
    prefix = b'RUS_TRANSCRIBER_QUEUE_TOKEN='
    matches = [item[len(prefix):] for item in raw.split(b'\x00') if item.startswith(prefix)]
    if len(matches) != 1:
        return None
    try:
        return matches[0].decode('ascii')
    except UnicodeDecodeError:
        return None


def terminate_group(pid, started, token, timeout=5.0):
    """Stop and terminate only verified visible members of the recorded group.

    PID handles pin each target. A per-claim inherited token disambiguates a reused
    group number if the original leader has already exited. Only the current PID
    namespace is visible; a member without a verifiable token causes a refusal.
    """
    if (type(pid) is not int or pid <= 0 or type(started) is not int or started < 0
            or not isinstance(token, str) or not token or len(token) > 128):
        raise CancellationError('invalid process identity')
    if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        raise CancellationError('pidfd signalling is unavailable')
    if pid == os.getpid() or pid == os.getpgrp():
        raise CancellationError('refusing to signal the caller group')
    handles, stopped = {}, set()
    killed = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            members = linux_processes.group_snapshot(pid, pid)
            if not members:
                try:
                    leader = linux_processes.read_stat(pid)
                except FileNotFoundError:
                    leader = None
                if leader and leader['started'] == started and leader['state'] != 'Z':
                    raise CancellationError('live leader is missing from group snapshot')
                return killed
            # Verify all new members before stopping any of them in this pass.
            new_handles = []
            for member in members:
                member_pid = member['pid']
                if member_pid in handles:
                    if handles[member_pid][1] != member['started']:
                        raise CancellationError('group member identity changed')
                    continue
                try:
                    fd = os.pidfd_open(member_pid, 0)
                except ProcessLookupError:
                    continue
                try:
                    checked = linux_processes.read_stat(member_pid)
                    if (checked['started'] != member['started'] or checked['group'] != pid
                            or checked['session'] != pid or _process_token(member_pid) != token
                            or (member_pid == pid and checked['started'] != started)):
                        raise CancellationError('group member identity is not confirmed')
                    handles[member_pid] = (fd, checked['started'])
                    new_handles.append((member_pid, fd))
                except (FileNotFoundError, ProcessLookupError):
                    try:
                        exited = _pidfd_exited(fd)
                    finally:
                        os.close(fd)
                    if exited:
                        continue
                    raise
                except BaseException:
                    os.close(fd)
                    raise
                if len(handles) > 4096:
                    raise CancellationError('process group is too large to cancel safely')
            for member_pid, fd in new_handles:
                try:
                    _signal(fd, signal.SIGSTOP)
                except ProcessLookupError:
                    del handles[member_pid]
                    os.close(fd)
                    continue
                stopped.add(fd)
            if all(member['pid'] in handles and member['state'] in ('T', 't') for member in members):
                break
            if time.monotonic() >= deadline:
                raise CancellationError('process group did not stop in time')
            time.sleep(0.05)
        for member_pid, (fd, _) in sorted(handles.items(), key=lambda item: item[0] == pid):
            try:
                _signal(fd, signal.SIGKILL)
                stopped.discard(fd)
                killed = True
            except ProcessLookupError:
                stopped.discard(fd)
        deadline = time.monotonic() + timeout
        while linux_processes.group_snapshot(pid, pid):
            if time.monotonic() >= deadline:
                raise CancellationError('process group did not terminate in time')
            time.sleep(0.05)
        return killed
    except BaseException:
        for fd in stopped:
            try:
                _signal(fd, signal.SIGCONT)
            except OSError:
                pass
        raise
    finally:
        for fd, _ in handles.values():
            os.close(fd)
