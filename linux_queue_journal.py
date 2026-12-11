"""Append-only Linux queue journal; process launch is handled separately."""
from contextlib import contextmanager
import json
import os
import re

import linux_queue_fs
import queue_state

_JOB = re.compile(r'[a-z0-9_-]{1,48}')
_ENTRY = re.compile(r'([a-z0-9_-]{1,48})\.([0-9]{8})\.event')
_MAX_EVENTS = 64


def validate_job_id(job_id):
    if not isinstance(job_id, str) or not _JOB.fullmatch(job_id):
        raise ValueError('invalid queue job id')
    return job_id


def _entry(name):
    match = _ENTRY.fullmatch(name)
    return (match.group(1), int(match.group(2))) if match else None


@contextmanager
def _scan(directory_fd):
    fd = os.open('.', os.O_RDONLY | os.O_DIRECTORY, dir_fd=directory_fd)
    try:
        with os.scandir(fd) as entries:
            yield entries
    finally:
        os.close(fd)


class EventJournal:
    def __init__(self, directory_fd):
        self.fd = directory_fd

    @contextmanager
    def _lock(self):
        import fcntl
        try:
            linux_queue_fs.create_new_file(self.fd, '.queue.lock', b'')
        except FileExistsError:
            pass
        fd = linux_queue_fs.open_existing_file(self.fd, '.queue.lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            opened = os.fstat(fd)
            current = os.stat('.queue.lock', dir_fd=self.fd, follow_symlinks=False)
            if (opened.st_dev, opened.st_ino, opened.st_nlink) != (current.st_dev, current.st_ino, 1):
                raise ValueError('queue lock changed while acquiring it')
            yield
        finally:
            os.close(fd)

    def locked(self):
        """Serialize queue changes with maintenance."""
        return self._lock()

    def _read_events(self, job_id):
        names = []
        with _scan(self.fd) as entries:
            for entry in entries:
                match = _entry(entry.name)
                if match and match[0] == job_id:
                    names.append((match[1], entry.name))
                    if len(names) > _MAX_EVENTS:
                        raise ValueError('too many queue events')
        names.sort()
        if [number for number, _ in names] != list(range(len(names))):
            raise ValueError('missing or duplicated queue event')
        state = None
        for _, name in names:
            fd = linux_queue_fs.open_existing_file(self.fd, name)
            with os.fdopen(fd, 'rb') as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError('queue event too large')
            state = queue_state.apply_event(state, json.loads(raw.decode('utf-8')))
        return state, len(names)

    def _append(self, job_id, number, event):
        if number >= _MAX_EVENTS:
            raise ValueError('too many queue events')
        raw = json.dumps(event, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        linux_queue_fs.create_new_file(self.fd, f'{job_id}.{number:08d}.event', raw)

    def enqueue(self, job_id, request):
        job_id = validate_job_id(job_id)
        if not isinstance(request, dict):
            raise ValueError('invalid request')
        with self._lock():
            state, number = self._read_events(job_id)
            event = {'kind': 'enqueue', 'request': request}
            queue_state.apply_event(state, event)
            self._append(job_id, number, event)

    def transition(self, job_id, event):
        job_id = validate_job_id(job_id)
        with self._lock():
            state, number = self._read_events(job_id)
            result = queue_state.apply_event(state, event)
            self._append(job_id, number, event)
            return result

    def claim_next(self, token, limit):
        """Claim an eligible job under the active-process limit, with bounded memory."""
        if type(limit) is not int or limit < 1:
            raise ValueError('invalid process limit')
        with self._lock():
            candidate = None
            active = 0
            with _scan(self.fd) as entries:
                for entry in entries:
                    parsed = _entry(entry.name)
                    if not parsed or parsed[1] != 0:
                        continue
                    job_id = parsed[0]
                    state, _ = self._read_events(job_id)
                    if state and state['state'] in ('starting', 'running', 'cancelling'):
                        active += 1
                    if state and state['state'] == 'queued' and (candidate is None or job_id < candidate):
                        candidate = job_id
            if candidate is None or active >= limit:
                return None
            state, number = self._read_events(candidate)
            event = {'kind': 'claim', 'token': token}
            result = queue_state.apply_event(state, event)
            self._append(candidate, number, event)
            return candidate, result

    def abandon_unstarted(self, job_id, token):
        """Resolve an unstarted claim without racing a cancellation or a runner."""
        job_id = validate_job_id(job_id)
        with self._lock():
            state, number = self._read_events(job_id)
            if not state or state.get('token') != token or 'pid' in state:
                return None
            kind = 'interrupt' if state['state'] == 'starting' else 'cancel_ack' if state['state'] == 'cancelling' else None
            if kind is None:
                return None
            event = {'kind': kind, 'token': token}
            result = queue_state.apply_event(state, event)
            self._append(job_id, number, event)
            return result

    def job_ids(self):
        """Iterate job IDs without holding all queue entries in memory."""
        with _scan(self.fd) as entries:
            for entry in entries:
                parsed = _entry(entry.name)
                if parsed and parsed[1] == 0:
                    yield parsed[0]

    def has_work_locked(self):
        """Check pending or active jobs while the caller holds the journal lock."""
        for job_id in self.job_ids():
            state, _ = self._read_events(job_id)
            if state and state['state'] in ('queued', 'starting', 'running', 'cancelling'):
                return True
        return False

    def status(self, job_id):
        job_id = validate_job_id(job_id)
        with self._lock():
            return self._read_events(job_id)[0]
