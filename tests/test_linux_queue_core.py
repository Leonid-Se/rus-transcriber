"""Synthetic core routing checks for the Linux queue; no real tasks are launched."""
import unittest
from unittest import mock

from tests import support_isolated_data

import core
import linux_queue_control as queue


class LinuxQueueCoreTests(unittest.TestCase):
    JOB = '20261211-010203-tabcde'

    def test_linux_worker_is_enqueued_without_direct_popen(self):
        with mock.patch.object(core.sys, 'platform', 'linux'), \
             mock.patch.object(queue, 'enqueue') as enqueue, \
             mock.patch.object(queue, 'ensure_dispatcher') as ensure, \
             mock.patch.object(core.subprocess, 'Popen') as popen:
            self.assertEqual(core.launch('worker.py', [], '/synthetic.wav', 'transcribe', job_id=self.JOB), self.JOB)
        enqueue.assert_called_once()
        ensure.assert_called_once()
        popen.assert_not_called()

    def test_queued_status_reports_dispatcher_failure_without_losing_job(self):
        with mock.patch.object(core, '_linux_queue_marker', return_value=True), \
             mock.patch.object(queue, 'status', return_value={'state': 'queued'}), \
             mock.patch.object(queue, 'read_status', return_value={'state': 'queued'}), \
             mock.patch.object(queue, 'ensure_dispatcher', side_effect=OSError('synthetic')):
            result = core.job_status(self.JOB)
        self.assertEqual(result['state'], 'queued')
        self.assertIn('queue_warning', result)

    def test_cancel_routes_to_queue_without_direct_signal(self):
        with mock.patch.object(core, '_linux_queue_marker', return_value=True), \
             mock.patch.object(queue, 'cancel', return_value={'state': 'cancelled', 'process_killed': False}), \
             mock.patch.object(core.os, 'kill') as kill:
            result = core.cancel_job(self.JOB)
        self.assertEqual(result['state'], 'cancelled')
        kill.assert_not_called()

    def test_unverified_queue_status_fails_closed(self):
        with mock.patch.object(core, '_linux_queue_marker', return_value=True), \
             mock.patch.object(queue, 'status', side_effect=ValueError('synthetic')):
            with self.assertRaises(core.CoreError):
                core.job_status(self.JOB)


if __name__ == '__main__':
    unittest.main()
