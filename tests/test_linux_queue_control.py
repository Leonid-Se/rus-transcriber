"""Synthetic checks for queue submission and dispatcher ownership."""
import contextlib
import sys
import types
import unittest
from unittest import mock

import linux_queue_control as control
import linux_queue_cancel
import linux_queue_dispatcher


class QueueControlTests(unittest.TestCase):
    def test_submit_never_overwrites_existing_job(self):
        journal = mock.Mock()
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal._read_events.return_value = ({'state': 'queued'}, 1)
        with mock.patch.object(control, '_open_bound_queue', return_value=42), \
             mock.patch.object(control.linux_queue_runner, 'command'), \
             mock.patch.object(control.linux_queue_journal, 'EventJournal', return_value=journal), \
             mock.patch.object(control.linux_queue_fs, 'create_new_file') as create, \
             mock.patch.object(control.os, 'close'):
            with self.assertRaises(ValueError):
                control.enqueue('/data', '/data/jobs', 'job', 'worker.py', '/audio', [], 'transcribe')
        create.assert_not_called()
        journal._append.assert_not_called()

    def test_submit_publishes_status_before_request(self):
        journal = mock.Mock()
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal._read_events.return_value = (None, 0)
        with mock.patch.object(control, '_open_bound_queue', return_value=42), \
             mock.patch.object(control.linux_queue_runner, 'command'), \
             mock.patch.object(control.linux_queue_journal, 'EventJournal', return_value=journal), \
             mock.patch.object(control.linux_queue_fs, 'create_new_file') as create, \
             mock.patch.object(control.os, 'close'):
            control.enqueue('/data', '/data/jobs', 'job', 'worker.py', '/audio', [], 'transcribe')
        self.assertEqual(create.call_args.args[:2], (42, 'job.json'))
        self.assertEqual(journal._append.call_args.args[:2], ('job', 0))
        self.assertEqual(journal._append.call_args.args[2]['kind'], 'enqueue')

    def test_queued_cancel_never_signals_a_process(self):
        journal = mock.Mock()
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal._read_events.return_value = ({'state': 'queued'}, 1)
        with mock.patch.object(control, '_open_bound_queue', return_value=42), \
             mock.patch.object(control.linux_queue_journal, 'EventJournal', return_value=journal), \
             mock.patch.object(control.os, 'close'), \
             mock.patch.object(linux_queue_cancel, 'terminate_group', return_value=True) as terminate:
            self.assertEqual(control.cancel('/data', '/data/jobs', 'job'),
                             {'state': 'cancelled', 'process_killed': False})
        terminate.assert_not_called()
        self.assertEqual(journal._append.call_args.args[2], {'kind': 'cancel'})

    def test_running_cancel_uses_recorded_identity(self):
        journal = mock.Mock()
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal._read_events.return_value = ({'state': 'running', 'pid': 12, 'started': 34, 'token': 'a'}, 2)
        with mock.patch.object(control, '_open_bound_queue', return_value=42), \
             mock.patch.object(control.linux_queue_journal, 'EventJournal', return_value=journal), \
             mock.patch.object(control.os, 'close'), \
             mock.patch.object(linux_queue_dispatcher, 'read_status', return_value='running'), \
             mock.patch.object(linux_queue_cancel, 'terminate_group', return_value=True) as terminate:
            self.assertEqual(control.cancel('/data', '/data/jobs', 'job'),
                             {'state': 'cancelled', 'process_killed': True})
        terminate.assert_called_once_with(12, 34, 'a')
        journal.transition.assert_called_once_with('job', {'kind': 'finish', 'token': 'a', 'result': 'cancelled'})

    def test_finished_status_is_preserved_without_signalling(self):
        journal = mock.Mock()
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal._read_events.return_value = ({'state': 'running', 'pid': 12, 'started': 34, 'token': 'a'}, 2)
        with mock.patch.object(control, '_open_bound_queue', return_value=42), \
             mock.patch.object(control.linux_queue_journal, 'EventJournal', return_value=journal), \
             mock.patch.object(control.os, 'close'), \
             mock.patch.object(linux_queue_dispatcher, 'read_status', return_value='done'), \
             mock.patch.object(linux_queue_cancel, 'terminate_group') as terminate:
            self.assertEqual(control.cancel('/data', '/data/jobs', 'job'),
                             {'state': 'done', 'process_killed': False})
        terminate.assert_not_called()
        journal._append.assert_not_called()

    def test_cancel_race_returns_terminal_result(self):
        for terminal in ('done', 'error', 'cancelled', 'interrupted'):
            with self.subTest(terminal=terminal):
                journal = mock.Mock()
                journal._lock = mock.Mock(return_value=contextlib.nullcontext())
                journal._read_events.return_value = ({'state': 'running', 'pid': 12, 'started': 34, 'token': 'a'}, 2)
                journal.transition.side_effect = ValueError('already finished')
                journal.status.return_value = {'state': terminal}
                with mock.patch.object(control, '_open_bound_queue', return_value=42), \
                     mock.patch.object(control.linux_queue_journal, 'EventJournal', return_value=journal), \
                     mock.patch.object(control.os, 'close'), \
                     mock.patch.object(linux_queue_dispatcher, 'read_status', return_value='running'), \
                     mock.patch.object(linux_queue_cancel, 'terminate_group', return_value=False):
                    self.assertEqual(control.cancel('/data', '/data/jobs', 'job'),
                                     {'state': terminal, 'process_killed': False})

    def test_unverified_process_is_not_marked_cancelled(self):
        journal = mock.Mock()
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal._read_events.return_value = ({'state': 'running', 'pid': 12, 'started': 34, 'token': 'a'}, 2)
        with mock.patch.object(control, '_open_bound_queue', return_value=42), \
             mock.patch.object(control.linux_queue_journal, 'EventJournal', return_value=journal), \
             mock.patch.object(control.os, 'close'), \
             mock.patch.object(linux_queue_dispatcher, 'read_status', return_value='running'), \
             mock.patch.object(linux_queue_cancel, 'terminate_group', side_effect=linux_queue_cancel.CancellationError):
            with self.assertRaises(linux_queue_cancel.CancellationError):
                control.cancel('/data', '/data/jobs', 'job')
        journal.transition.assert_not_called()

    def test_dispatcher_lock_is_passed_to_exactly_one_child(self):
        fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=mock.Mock())
        info = types.SimpleNamespace(st_dev=1, st_ino=2, st_nlink=1)
        with mock.patch.dict(sys.modules, {'fcntl': fake_fcntl}), \
             mock.patch.object(control, '_open_bound_queue', return_value=42), \
             mock.patch.object(control.linux_queue_fs, 'create_new_file'), \
             mock.patch.object(control.linux_queue_fs, 'open_existing_file', side_effect=[43, 44]), \
             mock.patch.object(control.os, 'stat', return_value=info), \
             mock.patch.object(control.os, 'fstat', return_value=info), \
             mock.patch.object(control.os, 'close'), \
             mock.patch.object(control.subprocess, 'Popen') as spawn:
            self.assertTrue(control.ensure_dispatcher('/data', '/data/jobs'))
        self.assertEqual(spawn.call_args.kwargs['pass_fds'], (43,))
        self.assertTrue(spawn.call_args.kwargs['start_new_session'])


if __name__ == '__main__':
    unittest.main()
