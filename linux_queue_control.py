"""Linux queue submission and dispatcher ownership; cancellation is separate."""
import json
import os
from pathlib import Path
import subprocess
import sys

import buildinfo
import linux_queue_fs
import linux_queue_journal
import linux_queue_runner
import queue_state

HERE = Path(__file__).resolve().parent


def _open_bound_queue(data, jobs):
    buildinfo.verify_application_start(HERE)
    expected = buildinfo.application_data_directory(HERE).resolve()
    if Path(data).absolute() != expected or Path(jobs).absolute() != expected / 'jobs':
        raise ValueError('queue data directory mismatch')
    return linux_queue_fs.open_queue(data, jobs)


def enqueue(data, jobs, job_id, script, source, args, kind, initial_state=None):
    """Publish status and immutable request without replacing an existing entry."""
    linux_queue_journal.validate_job_id(job_id)
    request = {'script': script, 'source': str(Path(source).absolute()), 'args': list(args)}
    linux_queue_runner.command(job_id, request, jobs)
    fd = _open_bound_queue(data, jobs)
    try:
        journal = linux_queue_journal.EventJournal(fd)
        with journal._lock():
            state, number = journal._read_events(job_id)
            event = {'kind': 'enqueue', 'request': request}
            queue_state.apply_event(state, event)
            status = {**(initial_state or {}), 'state': 'queued', 'kind': kind, 'file': str(source)}
            raw = json.dumps(status, ensure_ascii=False).encode('utf-8')
            linux_queue_fs.create_new_file(fd, job_id + '.json', raw)
            journal._append(job_id, number, event)
    finally:
        os.close(fd)


def ensure_dispatcher(data, jobs):
    """Transfer one exclusive dispatcher lock to the child, avoiding one waiter per job."""
    import fcntl
    fd = _open_bound_queue(data, jobs)
    lock_fd = log_fd = None
    try:
        try:
            linux_queue_fs.create_new_file(fd, '.dispatcher.lock', b'')
        except FileExistsError:
            pass
        lock_fd = linux_queue_fs.open_existing_file(fd, '.dispatcher.lock')
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        current, opened = os.stat('.dispatcher.lock', dir_fd=fd, follow_symlinks=False), os.fstat(lock_fd)
        if (opened.st_dev, opened.st_ino, opened.st_nlink) != (current.st_dev, current.st_ino, 1):
            raise ValueError('dispatcher lock changed')
        try:
            linux_queue_fs.create_new_file(fd, '.dispatcher.log', b'')
        except FileExistsError:
            pass
        log_fd = linux_queue_fs.open_existing_file(fd, '.dispatcher.log', append=True)
        cmd = [sys.executable, '-B', str(HERE / 'linux_queue_dispatcher.py'), '--data-dir', str(data),
               '--jobs-dir', str(jobs), '--lock-fd', str(lock_fd)]
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_fd, stderr=log_fd, cwd=str(HERE),
                         start_new_session=True, close_fds=True, pass_fds=(lock_fd,))
        return True
    finally:
        if log_fd is not None:
            os.close(log_fd)
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(fd)


def status(data, jobs, job_id):
    linux_queue_journal.validate_job_id(job_id)
    fd = _open_bound_queue(data, jobs)
    try:
        return linux_queue_journal.EventJournal(fd).status(job_id)
    finally:
        os.close(fd)


def read_status(data, jobs, job_id):
    linux_queue_journal.validate_job_id(job_id)
    fd = _open_bound_queue(data, jobs)
    try:
        entry = linux_queue_fs.open_existing_file(fd, job_id + '.json')
        with os.fdopen(entry, 'rb') as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError('job status is too large')
        result = json.loads(raw.decode('utf-8'))
        if not isinstance(result, dict):
            raise ValueError('invalid job status')
        return result
    finally:
        os.close(fd)


def cancel(data, jobs, job_id):
    """Cancel a queued request or a verified running group; unknown states fail closed."""
    import linux_queue_cancel
    import linux_queue_dispatcher
    linux_queue_journal.validate_job_id(job_id)
    fd = _open_bound_queue(data, jobs)
    try:
        journal = linux_queue_journal.EventJournal(fd)
        with journal._lock():
            state, number = journal._read_events(job_id)
            if state is None:
                return None
            current = state['state']
            if current in ('done', 'error', 'cancelled', 'interrupted'):
                return {'state': current, 'process_killed': False}
            if current == 'running':
                finished = linux_queue_dispatcher.read_status(fd, job_id)
                if finished in ('done', 'error'):
                    return {'state': finished, 'process_killed': False}
            if current in ('queued', 'starting', 'running'):
                event = {'kind': 'cancel'}
                state = queue_state.apply_event(state, event)
                journal._append(job_id, number, event)
            if state['state'] == 'cancelled':
                return {'state': 'cancelled', 'process_killed': False}
            if state['state'] != 'cancelling':
                raise ValueError('unsupported cancellation state')
            if 'pid' not in state:
                return {'state': 'cancelling', 'process_killed': False}
            pid, started, token = state['pid'], state['started'], state['token']
        killed = linux_queue_cancel.terminate_group(pid, started, token)
        try:
            journal.transition(job_id, {'kind': 'finish', 'token': token, 'result': 'cancelled'})
        except ValueError:
            current = journal.status(job_id)
            if not current or current.get('state') not in ('done', 'error', 'cancelled', 'interrupted'):
                raise
            return {'state': current['state'], 'process_killed': killed}
        return {'state': 'cancelled', 'process_killed': killed}
    finally:
        os.close(fd)
