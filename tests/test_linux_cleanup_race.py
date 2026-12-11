"""Synthetic Linux cleanup versus queue publication, including interruption."""
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests import support_isolated_data
import core
import data_io
import linux_queue_control
import linux_queue_fs
import paths


@unittest.skipUnless(sys.platform == 'linux', 'Linux queue')
class CleanupRaceTests(unittest.TestCase):
    def test_cleanup_waits_for_enqueue_and_keeps_active_status(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'
            jobs = data / 'jobs'
            jobs.mkdir(parents=True)
            job = '20260101-000001-tabcde'
            published, resume, cleaned = threading.Event(), threading.Event(), threading.Event()
            errors = []
            original = linux_queue_fs.create_new_file

            def create(fd, name, content):
                original(fd, name, content)
                if name == job + '.json':
                    published.set()
                    if not resume.wait(10):
                        raise TimeoutError('test did not release enqueue')

            def enqueue():
                try:
                    linux_queue_control.enqueue(data, jobs, job, 'worker.py', '/synthetic.wav', [], 'transcribe')
                except BaseException as exc:
                    errors.append(exc)

            def cleanup():
                try:
                    data_io.cleanup_jobs(0, apply=True)
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    cleaned.set()

            with mock.patch.object(paths, 'DATA_DIR', data), mock.patch.object(paths, 'JOBS', jobs), \
                 mock.patch.object(core, 'job_process_alive', return_value=False), \
                 mock.patch.object(linux_queue_fs, '_mount_type'), \
                 mock.patch.object(linux_queue_control, '_open_bound_queue',
                                   side_effect=lambda a, b: linux_queue_fs.open_queue(a, b)), \
                 mock.patch.object(linux_queue_fs, 'create_new_file', side_effect=create):
                producer = threading.Thread(target=enqueue)
                cleaner = threading.Thread(target=cleanup)
                producer.start()
                try:
                    self.assertTrue(published.wait(10))
                    cleaner.start()
                    self.assertFalse(cleaned.wait(0.3))
                finally:
                    resume.set()
                    producer.join(10)
                    if cleaner.ident is not None:
                        cleaner.join(10)
                self.assertFalse(producer.is_alive())
                self.assertFalse(cleaner.is_alive())
                self.assertEqual(errors, [])
                self.assertTrue((jobs / (job + '.json')).is_file())
                self.assertTrue((jobs / (job + '.00000000.event')).is_file())

    def test_interrupted_publication_leaves_no_event_and_cleanup_can_remove_orphan(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'
            jobs = data / 'jobs'
            jobs.mkdir(parents=True)
            job = '20260101-000001-tabcde'
            original = linux_queue_fs.create_new_file

            def create(fd, name, content):
                if name == job + '.00000000.event':
                    raise OSError('synthetic publication failure')
                return original(fd, name, content)

            with mock.patch.object(paths, 'DATA_DIR', data), mock.patch.object(paths, 'JOBS', jobs), \
                 mock.patch.object(core, 'job_process_alive', return_value=False), \
                 mock.patch.object(linux_queue_fs, '_mount_type'), \
                 mock.patch.object(linux_queue_control, '_open_bound_queue',
                                   side_effect=lambda a, b: linux_queue_fs.open_queue(a, b)), \
                 mock.patch.object(linux_queue_fs, 'create_new_file', side_effect=create):
                with self.assertRaisesRegex(OSError, 'synthetic publication failure'):
                    linux_queue_control.enqueue(data, jobs, job, 'worker.py', '/synthetic.wav', [], 'transcribe')
                self.assertTrue((jobs / (job + '.json')).exists())
                self.assertFalse((jobs / (job + '.00000000.event')).exists())
                data_io.cleanup_jobs(0, apply=True)
                self.assertFalse((jobs / (job + '.json')).exists())
                self.assertFalse((jobs / (job + '.00000000.event')).exists())
