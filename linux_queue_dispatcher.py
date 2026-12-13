"""One Linux queue dispatcher per data directory; runs only claimed workers."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import linux_processes
import linux_queue_fs
import linux_queue_journal

HERE = Path(__file__).resolve().parent
_FINISHED = frozenset(('done', 'error', 'cancelled'))


def read_status(fd, job_id):
    try:
        entry = linux_queue_fs.open_existing_file(fd, job_id + '.json')
        with os.fdopen(entry, 'rb') as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError('job status is too large')
        value = json.loads(raw.decode('utf-8'))
        return value.get('state') if isinstance(value, dict) else None
    except FileNotFoundError:
        return None


def _group_active(pid, started):
    """True/False only with a visible group snapshot; errors remain unknown."""
    try:
        try:
            leader = linux_processes.read_stat(pid)
        except FileNotFoundError:
            leader = None
        if leader and leader['started'] == started and leader['state'] != 'Z':
            return True
        return bool(linux_processes.group_snapshot(pid, pid))
    except (OSError, ValueError):
        return None


def reconcile(journal):
    """Close completed claims only after the visible group is empty."""
    for job_id, state in journal.states():
        if not state or state['state'] not in ('running', 'cancelling'):
            continue
        if 'pid' not in state:
            if state['state'] == 'cancelling':
                try:
                    journal.abandon_unstarted(job_id, state['token'])
                except (OSError, ValueError):
                    print(f'Очередь: не удалось проверить задачу {job_id}', file=sys.stderr, flush=True)
            continue
        active = _group_active(state['pid'], state['started'])
        if active is not False:
            continue
        try:
            result = read_status(journal.fd, job_id)
        except (OSError, ValueError, TypeError):
            print(f'Очередь: статус задачи {job_id} недоступен или повреждён', file=sys.stderr, flush=True)
            result = None
        if result not in _FINISHED:
            result = 'cancelled' if state['state'] == 'cancelling' else 'error'
        try:
            journal.transition(job_id, {'kind': 'finish', 'token': state['token'], 'result': result})
        except ValueError:
            pass  # another participant completed the same claim or the journal changed
        except OSError:
            print(f'Очередь: не удалось проверить задачу {job_id}', file=sys.stderr, flush=True)


def recover_unstarted(journal):
    """A new dispatcher invalidates incomplete claims before a runner can execute them."""
    for job_id, state in journal.states():
        if state and state['state'] in ('starting', 'cancelling') and 'pid' not in state:
            try:
                journal.abandon_unstarted(job_id, state['token'])
            except (OSError, ValueError):
                print(f'Очередь: не удалось проверить задачу {job_id}', file=sys.stderr, flush=True)


def _start_runner(journal, job_id, token, data, jobs):
    name = job_id + '.log'
    linux_queue_fs.create_new_file(journal.fd, name, b'')
    log_fd = linux_queue_fs.open_existing_file(journal.fd, name, append=True)
    try:
        cmd = [sys.executable, '-B', str(HERE / 'linux_queue_runner.py'), '--data-dir', str(data),
               '--jobs-dir', str(jobs), '--job-id', job_id, '--token', token]
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_fd, stderr=log_fd,
                                cwd=str(HERE), start_new_session=True, close_fds=True,
                                env={**os.environ, 'RUS_TRANSCRIBER_QUEUE_TOKEN': token})
    finally:
        os.close(log_fd)


def dispatch_once(journal, limit, data, jobs, spawn=_start_runner):
    token = uuid.uuid4().hex
    claim = journal.claim_next(token, limit)
    if claim is None:
        return None
    job_id, _ = claim
    try:
        return job_id, token, spawn(journal, job_id, token, data, jobs)
    except (OSError, ValueError):
        journal.abandon_unstarted(job_id, token)
        raise


def schedule_once(journal, data, jobs, load_config, allocation_lock):
    """Serialize reading the live limit and process creation with config changes."""
    with allocation_lock:
        limit = max(1, int(load_config().get('max_heavy_jobs', 2)))
        return dispatch_once(journal, limit, data, jobs)


def collect_children(journal, children):
    running = []
    for job_id, token, child in children:
        if child.poll() is None:
            running.append((job_id, token, child))
        else:
            try:
                journal.abandon_unstarted(job_id, token)
            except (OSError, ValueError):
                print(f'Очередь: не удалось проверить задачу {job_id}', file=sys.stderr, flush=True)
    return running


def release_if_idle(journal, lock_fd):
    """Release dispatcher ownership while enqueue is excluded."""
    with journal._lock():
        if journal.has_work_locked():
            return False
        os.close(lock_fd)
        return True


def serve(data, jobs, inherited_lock=None):
    import buildinfo
    buildinfo.verify_application_start(HERE)
    expected = buildinfo.application_data_directory(HERE).resolve()
    if Path(data).absolute() != expected or Path(jobs).absolute() != expected / 'jobs':
        raise ValueError('dispatcher data directory mismatch')
    import fcntl
    fd = linux_queue_fs.open_queue(data, jobs)
    lock_fd = inherited_lock
    try:
        if lock_fd is None:
            try:
                linux_queue_fs.create_new_file(fd, '.dispatcher.lock', b'')
            except FileExistsError:
                pass
            lock_fd = linux_queue_fs.open_existing_file(fd, '.dispatcher.lock')
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        opened = os.fstat(lock_fd)
        current = os.stat('.dispatcher.lock', dir_fd=fd, follow_symlinks=False)
        if (opened.st_dev, opened.st_ino, opened.st_nlink) != (current.st_dev, current.st_ino, 1):
            raise ValueError('dispatcher lock changed')
        import settings
        import paths
        if paths.DATA_DIR != Path(data).resolve() or paths.JOBS != Path(jobs).absolute():
            raise ValueError('dispatcher data directory mismatch')
        journal = linux_queue_journal.EventJournal(fd)
        recover_unstarted(journal)
        children = []
        idle_since = time.monotonic()
        while True:
            children = collect_children(journal, children)
            reconcile(journal)
            import jobslots
            try:
                child = schedule_once(journal, data, jobs, settings.load_config,
                                      jobslots.file_lock(paths.JOBS / 'slots' / 'allocation.lock'))
                if child is not None:
                    children.append(child)
                    idle_since = time.monotonic()
            except (OSError, ValueError) as exc:
                print(f'Очередь: запуск не удался: {exc}', file=sys.stderr, flush=True)
            if time.monotonic() - idle_since >= 5:
                # Release dispatcher ownership under the same lock as enqueue.
                if release_if_idle(journal, lock_fd):
                    lock_fd = None
                    return 0
                idle_since = time.monotonic()
            time.sleep(0.5)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--jobs-dir', required=True)
    parser.add_argument('--lock-fd', type=int)
    args = parser.parse_args(argv)
    return serve(args.data_dir, args.jobs_dir, args.lock_fd)


if __name__ == '__main__':
    sys.exit(main())
