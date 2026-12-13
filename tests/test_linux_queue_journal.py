"""Synthetic and Linux-only checks of immutable queue event naming and transitions."""
import contextlib
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import linux_queue_fs
import linux_queue_journal
import linux_processes
import linux_queue_cancel
import linux_queue_dispatcher


class QueueJournalTests(unittest.TestCase):
    def test_strict_event_names(self):
        self.assertEqual(linux_queue_journal._entry('a-1.00000002.event'), ('a-1', 2))
        for name in ('../a.00000000.event', 'A.00000000.event', 'a.2.event', 'a.00000000.event.tmp'):
            self.assertIsNone(linux_queue_journal._entry(name))

    def test_claim_next_selects_oldest_queued(self):
        journal = linux_queue_journal.EventJournal(-1)
        entries = [mock.Mock(name='unused') for _ in range(3)]
        for entry, name in zip(entries, ('c.00000000.event', 'a.00000000.event', 'b.00000000.event')):
            entry.name = name
        scan = mock.MagicMock()
        scan.__enter__.return_value = iter(entries)
        states = {'a': ({'state': 'cancelled'}, 2), 'b': ({'state': 'queued'}, 1),
                  'c': ({'state': 'queued'}, 1)}
        with mock.patch.object(journal, '_lock', return_value=contextlib.nullcontext()), \
             mock.patch.object(journal, '_states_locked', return_value=iter((job, state, number) for job, (state, number) in states.items())), \
             mock.patch.object(journal, '_append') as append:
            chosen, state = journal.claim_next('token', 2)
        self.assertEqual(chosen, 'b')
        self.assertEqual(state['state'], 'starting')
        append.assert_called_once_with('b', 1, {'kind': 'claim', 'token': 'token'})

    def test_limit_counts_active_even_when_number_exceeds_new_limit(self):
        journal = linux_queue_journal.EventJournal(-1)
        entries = [mock.Mock() for _ in range(3)]
        for entry, name in zip(entries, ('a.00000000.event', 'b.00000000.event', 'c.00000000.event')):
            entry.name = name
        scan = mock.MagicMock()
        scan.__enter__.return_value = iter(entries)
        states = {'a': ({'state': 'running'}, 2), 'b': ({'state': 'running'}, 2),
                  'c': ({'state': 'queued'}, 1)}
        with mock.patch.object(journal, '_lock', return_value=contextlib.nullcontext()), \
             mock.patch.object(journal, '_states_locked', return_value=iter((job, state, number) for job, (state, number) in states.items())), \
             mock.patch.object(journal, '_append') as append:
            self.assertIsNone(journal.claim_next('token', 1))
        append.assert_not_called()

    @unittest.skipUnless(sys.platform == 'linux', 'Linux descriptor operations')
    def test_batched_scan_handles_shared_prefix_and_corrupt_events(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'
            jobs = data / 'jobs'
            jobs.mkdir(parents=True)
            with mock.patch.object(linux_queue_fs, '_mount_type'):
                fd = linux_queue_fs.open_queue(data, jobs)
                try:
                    journal = linux_queue_journal.EventJournal(fd)
                    for i in range(300):
                        name = f'sharedprefix-{i:04d}.00000000.event'
                        (jobs / name).write_text('{"kind":"enqueue","request":{}}', encoding='utf-8')
                    self.assertEqual(len(list(journal.states())), 300)
                    self.assertEqual(journal.claim_next('token', 2)[0], 'sharedprefix-0000')
                    (jobs / 'sharedprefix-0001.00000002.event').write_text('{}', encoding='utf-8')
                    states = dict(journal.states())
                    self.assertEqual(states['sharedprefix-0001']['state'], 'unknown')
                finally:
                    os.close(fd)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux descriptor operations')
    def test_bad_status_does_not_block_independent_job_after_group_exits(self):
        for raw in (b'{broken', b'\xff', b'x' * (1024 * 1024 + 1)):
            with self.subTest(size=len(raw)), tempfile.TemporaryDirectory() as d:
                data = Path(d) / 'data'; jobs = data / 'jobs'; jobs.mkdir(parents=True)
                with mock.patch.object(linux_queue_fs, '_mount_type'):
                    fd = linux_queue_fs.open_queue(data, jobs)
                    try:
                        journal = linux_queue_journal.EventJournal(fd)
                        journal.enqueue('bad', {'script': 'synthetic'})
                        journal.transition('bad', {'kind': 'claim', 'token': 'a'})
                        journal.transition('bad', {'kind': 'start', 'token': 'a', 'pid': 123, 'started': 10})
                        (jobs / 'bad.json').write_bytes(raw)
                        journal.enqueue('next', {'script': 'synthetic'})
                        with mock.patch.object(linux_queue_dispatcher, '_group_active', return_value=False):
                            linux_queue_dispatcher.reconcile(journal)
                        self.assertEqual(journal.status('bad')['state'], 'error')
                        self.assertEqual((jobs / 'bad.json').read_bytes(), raw)
                        self.assertEqual(journal.claim_next('b', 1)[0], 'next')
                    finally:
                        os.close(fd)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux descriptor operations')
    def test_bad_event_reserves_slot_and_is_never_claimed(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'; jobs = data / 'jobs'; jobs.mkdir(parents=True)
            with mock.patch.object(linux_queue_fs, '_mount_type'):
                fd = linux_queue_fs.open_queue(data, jobs)
                try:
                    journal = linux_queue_journal.EventJournal(fd)
                    (jobs / 'bad.00000000.event').write_bytes(b'{broken')
                    journal.enqueue('next', {'script': 'synthetic'})
                    self.assertIsNone(journal.claim_next('a', 1))
                    self.assertEqual(journal.claim_next('b', 2)[0], 'next')
                    journal.transition('next', {'kind': 'start', 'token': 'b', 'pid': 456, 'started': 20})
                    journal.transition('next', {'kind': 'finish', 'token': 'b', 'result': 'done'})
                    self.assertEqual(journal.status('next')['state'], 'done')
                    self.assertIsNone(journal.claim_next('c', 2))
                    self.assertEqual((jobs / 'bad.00000000.event').read_bytes(), b'{broken')
                    self.assertTrue(journal.has_work_locked())
                finally:
                    os.close(fd)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux descriptor operations')
    def test_bad_status_does_not_release_unconfirmed_running_process(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'; jobs = data / 'jobs'; jobs.mkdir(parents=True)
            with mock.patch.object(linux_queue_fs, '_mount_type'):
                fd = linux_queue_fs.open_queue(data, jobs)
                try:
                    journal = linux_queue_journal.EventJournal(fd)
                    journal.enqueue('bad', {})
                    journal.transition('bad', {'kind': 'claim', 'token': 'a'})
                    journal.transition('bad', {'kind': 'start', 'token': 'a', 'pid': 123, 'started': 10})
                    (jobs / 'bad.json').write_bytes(b'{broken')
                    journal.enqueue('next', {})
                    with mock.patch.object(linux_queue_dispatcher, '_group_active', return_value=None):
                        linux_queue_dispatcher.reconcile(journal)
                    self.assertEqual(journal.status('bad')['state'], 'running')
                    self.assertIsNone(journal.claim_next('b', 1))
                finally:
                    os.close(fd)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux descriptor operations')
    def test_missing_first_event_and_symlink_are_unverified_jobs(self):
        for kind in ('missing-first', 'symlink'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                data = Path(d) / 'data'; jobs = data / 'jobs'; jobs.mkdir(parents=True)
                with mock.patch.object(linux_queue_fs, '_mount_type'):
                    fd = linux_queue_fs.open_queue(data, jobs)
                    try:
                        journal = linux_queue_journal.EventJournal(fd)
                        if kind == 'missing-first':
                            (jobs / 'bad.00000001.event').write_bytes(b'{}')
                        else:
                            (jobs / 'synthetic-target').write_bytes(b'{}')
                            (jobs / 'bad.00000000.event').symlink_to('synthetic-target')
                        journal.enqueue('next', {})
                        self.assertIsNone(journal.claim_next('a', 1))
                        self.assertEqual(journal.claim_next('b', 2)[0], 'next')
                    finally:
                        os.close(fd)

    @unittest.skipUnless(sys.platform == 'linux' and hasattr(os, 'pidfd_open'), 'Linux pidfd required')
    def test_many_requests_and_lowered_limit_with_real_synthetic_processes(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'
            jobs = data / 'jobs'
            jobs.mkdir(parents=True)
            with mock.patch.object(linux_queue_fs, '_mount_type'):
                fd = linux_queue_fs.open_queue(data, jobs)
                workers = []
                try:
                    journal = linux_queue_journal.EventJournal(fd)
                    for i in range(8):
                        journal.enqueue(str(i), {'script': 'synthetic'})
                    for i in range(2):
                        token = 'token' + str(i)
                        job_id, _ = journal.claim_next(token, 2)
                        worker = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'],
                                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                  stderr=subprocess.DEVNULL, start_new_session=True,
                                                  env=dict(os.environ, RUS_TRANSCRIBER_QUEUE_TOKEN=token))
                        workers.append((job_id, token, worker))
                        started = linux_processes.read_stat(worker.pid)['started']
                        journal.transition(job_id, {'kind': 'start', 'token': token,
                                                    'pid': worker.pid, 'started': started})
                    self.assertIsNone(journal.claim_next('extra', 2))
                    job_id, token, worker = workers[0]
                    started = linux_processes.read_stat(worker.pid)['started']
                    linux_queue_cancel.terminate_group(worker.pid, started, token)
                    worker.wait(timeout=10)
                    journal.transition(job_id, {'kind': 'finish', 'token': token, 'result': 'cancelled'})
                    self.assertIsNone(journal.claim_next('extra', 1))
                    job_id, token, worker = workers[1]
                    started = linux_processes.read_stat(worker.pid)['started']
                    linux_queue_cancel.terminate_group(worker.pid, started, token)
                    worker.wait(timeout=10)
                    journal.transition(job_id, {'kind': 'finish', 'token': token, 'result': 'cancelled'})
                    self.assertIsNotNone(journal.claim_next('next', 1))
                finally:
                    for _, _, worker in workers:
                        if worker.poll() is None:
                            worker.kill()
                            worker.wait(timeout=10)
                    os.close(fd)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux descriptor operations')
    def test_persistent_transitions_and_no_duplicate_enqueue(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'
            jobs = data / 'jobs'
            jobs.mkdir(parents=True)
            with mock.patch.object(linux_queue_fs, '_mount_type'):
                fd = linux_queue_fs.open_queue(data, jobs)
                try:
                    journal = linux_queue_journal.EventJournal(fd)
                    journal.enqueue('a', {'script': 'synthetic'})
                    with self.assertRaises(ValueError):
                        journal.enqueue('a', {'script': 'different'})
                    journal.transition('a', {'kind': 'claim', 'token': 'one'})
                    journal.transition('a', {'kind': 'cancel'})
                    with self.assertRaises(ValueError):
                        journal.transition('a', {'kind': 'start', 'token': 'one', 'pid': 12, 'started': 34})
                    self.assertEqual(journal.status('a')['state'], 'cancelling')
                finally:
                    os.close(fd)


if __name__ == '__main__':
    unittest.main()
