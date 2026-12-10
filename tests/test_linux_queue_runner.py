"""Synthetic checks of the queue launch handshake; no real tasks are started."""
import contextlib
import io
import sys
import unittest
from unittest import mock

import linux_queue_runner


class QueueRunnerTests(unittest.TestCase):
    def test_confirmed_claim_records_identity_before_exec(self):
        journal = mock.Mock()
        journal.fd = 42
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal._read_events.return_value = ({'state': 'starting', 'token': 'a',
                                              'request': {'script': 'worker.py', 'source': '/synthetic.wav',
                                                          'args': []}}, 2)
        with mock.patch.object(linux_queue_runner.Path, 'is_absolute', return_value=True), \
             mock.patch.object(linux_queue_runner.linux_queue_fs, 'open_existing_file', return_value=99), \
             mock.patch.object(linux_queue_runner.os, 'fdopen', return_value=io.BytesIO(b'{"state":"queued"}')), \
             mock.patch.object(linux_queue_runner.linux_queue_fs, 'create_new_file') as create:
            command = linux_queue_runner.prepare_launch(journal, 'a', 'a', '/jobs', 12, 34)
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(journal._append.call_args.args[2]['kind'], 'start')
        create.assert_called_once_with(42, 'a.pid', b'12 34')

    def test_cancelled_or_wrong_claim_never_records_a_start(self):
        for state in ({'state': 'cancelling', 'token': 'a'}, {'state': 'starting', 'token': 'other'}):
            journal = mock.Mock()
            journal._lock = mock.Mock(return_value=contextlib.nullcontext())
            journal._read_events.return_value = (state, 2)
            with self.assertRaises(ValueError):
                linux_queue_runner.prepare_launch(journal, 'a', 'a', '/jobs', 12, 34)
            journal._append.assert_not_called()

    def test_pid_publication_failure_records_error_and_never_executes(self):
        journal = mock.Mock()
        journal.fd = 42
        journal._lock = mock.Mock(return_value=contextlib.nullcontext())
        journal._read_events.return_value = ({'state': 'starting', 'token': 'a',
                                              'request': {'script': 'worker.py', 'source': '/x', 'args': []}}, 2)
        with mock.patch.object(linux_queue_runner.Path, 'is_absolute', return_value=True), \
             mock.patch.object(linux_queue_runner.linux_queue_fs, 'open_existing_file', return_value=99), \
             mock.patch.object(linux_queue_runner.os, 'fdopen', return_value=io.BytesIO(b'{"state":"queued"}')), \
             mock.patch.object(linux_queue_runner.linux_queue_fs, 'create_new_file',
                               side_effect=OSError('synthetic failure')):
            with self.assertRaises(OSError):
                linux_queue_runner.prepare_launch(journal, 'a', 'a', '/jobs', 12, 34)
        self.assertEqual([call.args[2]['kind'] for call in journal._append.call_args_list], ['start', 'finish'])
        self.assertEqual(journal._append.call_args.args[2]['result'], 'error')

    def test_request_refuses_other_scripts_and_status_override(self):
        for request in ({'script': 'other.py', 'source': '/x', 'args': []},
                        {'script': 'worker.py', 'source': '/x', 'args': ['--status=/outside']},
                        {'script': 'worker.py', 'source': '/x', 'args': ['--stat=/outside']}):
            with mock.patch.object(linux_queue_runner.Path, 'is_absolute', return_value=True), \
                 self.assertRaises(ValueError):
                linux_queue_runner._command('a', request, '/jobs')


if __name__ == '__main__':
    unittest.main()
