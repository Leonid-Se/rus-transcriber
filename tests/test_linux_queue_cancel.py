"""Synthetic checks for pidfd cancellation; no real process is signalled."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import signal
import unittest
from unittest import mock

import linux_queue_cancel as cancel


class CancellationTests(unittest.TestCase):
    def setUp(self):
        self.stack = []
        for obj, name, value in ((os, 'pidfd_open', mock.Mock(side_effect=[100, 101])),
                                 (os, 'getpid', mock.Mock(return_value=50)),
                                 (os, 'getpgrp', mock.Mock(return_value=40)),
                                 (os, 'close', mock.Mock()),
                                 (signal, 'pidfd_send_signal', mock.Mock()),
                                 (signal, 'SIGSTOP', 19), (signal, 'SIGKILL', 9), (signal, 'SIGCONT', 18)):
            patcher = mock.patch.object(obj, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.leader = {'pid': 12, 'state': 'S', 'parent': 1, 'group': 12, 'session': 12, 'started': 34}
        self.child = {'pid': 13, 'state': 'S', 'parent': 12, 'group': 12, 'session': 12, 'started': 35}

    def test_wrong_identity_never_signals_even_to_resume(self):
        with mock.patch.object(cancel.linux_processes, 'group_snapshot', return_value=[self.leader]), \
             mock.patch.object(cancel.linux_processes, 'read_stat', return_value={**self.leader, 'started': 99}), \
             mock.patch.object(cancel, '_process_token', return_value='a'), mock.patch.object(cancel, '_signal') as send:
            with self.assertRaises(cancel.CancellationError):
                cancel.terminate_group(12, 34, 'a')
        send.assert_not_called()

    def test_stops_then_kills_verified_members(self):
        stopped = [{**self.leader, 'state': 'T'}, {**self.child, 'state': 'T'}]
        with mock.patch.object(cancel.linux_processes, 'read_stat', side_effect=[self.leader, self.child]), \
             mock.patch.object(cancel.linux_processes, 'group_snapshot',
                               side_effect=[[self.leader, self.child], stopped, []]), \
             mock.patch.object(cancel, '_process_token', return_value='a'), \
             mock.patch.object(cancel.time, 'sleep'), mock.patch.object(cancel, '_signal') as send:
            self.assertTrue(cancel.terminate_group(12, 34, 'a'))
        self.assertEqual(send.call_args_list, [mock.call(100, signal.SIGSTOP), mock.call(101, signal.SIGSTOP),
                                               mock.call(101, signal.SIGKILL), mock.call(100, signal.SIGKILL)])

    def test_refused_child_stop_resumes_only_stopped_leader(self):
        with mock.patch.object(cancel.linux_processes, 'read_stat', side_effect=[self.leader, self.child]), \
             mock.patch.object(cancel.linux_processes, 'group_snapshot', return_value=[self.leader, self.child]), \
             mock.patch.object(cancel, '_process_token', return_value='a'), \
             mock.patch.object(cancel, '_signal', side_effect=[None, PermissionError('synthetic'), None]) as send:
            with self.assertRaises(PermissionError):
                cancel.terminate_group(12, 34, 'a')
        self.assertEqual(send.call_args_list, [mock.call(100, signal.SIGSTOP), mock.call(101, signal.SIGSTOP),
                                               mock.call(100, signal.SIGCONT)])

    def test_missing_leader_is_safe_only_with_matching_token(self):
        stopped = [{**self.child, 'state': 'T'}]
        with mock.patch.object(cancel.linux_processes, 'read_stat', return_value=self.child), \
             mock.patch.object(cancel.linux_processes, 'group_snapshot',
                               side_effect=[[self.child], stopped, []]), \
             mock.patch.object(cancel, '_process_token', return_value='a'), \
             mock.patch.object(cancel.time, 'sleep'), mock.patch.object(cancel, '_signal') as send:
            self.assertTrue(cancel.terminate_group(12, 34, 'a'))
        self.assertEqual(send.call_args_list, [mock.call(100, signal.SIGSTOP), mock.call(100, signal.SIGKILL)])

    def test_empty_snapshot_does_not_hide_live_leader(self):
        with mock.patch.object(cancel.linux_processes, 'group_snapshot', return_value=[]), \
             mock.patch.object(cancel.linux_processes, 'read_stat', return_value=self.leader), \
             mock.patch.object(cancel, '_signal') as send:
            with self.assertRaises(cancel.CancellationError):
                cancel.terminate_group(12, 34, 'a')
        send.assert_not_called()

    def test_exited_process_during_identity_check_is_rescanned(self):
        for missing in ('stat', 'environ'):
            with self.subTest(missing=missing), \
                 mock.patch.object(cancel.linux_processes, 'group_snapshot', side_effect=[[self.leader], []]), \
                 mock.patch.object(cancel.linux_processes, 'read_stat',
                                   side_effect=[FileNotFoundError(), FileNotFoundError()] if missing == 'stat' else [self.leader, FileNotFoundError()]), \
                 mock.patch.object(cancel, '_process_token', side_effect=FileNotFoundError() if missing == 'environ' else None), \
                 mock.patch.object(cancel, '_pidfd_exited', return_value=True, create=True), \
                 mock.patch.object(cancel, '_signal') as send:
                self.assertFalse(cancel.terminate_group(12, 34, 'a'))
                send.assert_not_called()
            os.pidfd_open.side_effect = [100, 101]

    def test_missing_proc_for_live_pidfd_still_refuses(self):
        with mock.patch.object(cancel.linux_processes, 'group_snapshot', return_value=[self.leader]), \
             mock.patch.object(cancel.linux_processes, 'read_stat', side_effect=FileNotFoundError()), \
             mock.patch.object(cancel, '_pidfd_exited', return_value=False, create=True), \
             mock.patch.object(cancel, '_signal') as send:
            with self.assertRaises(FileNotFoundError):
                cancel.terminate_group(12, 34, 'a')
            send.assert_not_called()

    def test_process_disappears_before_stop_is_rescanned(self):
        with mock.patch.object(cancel.linux_processes, 'group_snapshot', side_effect=[[self.leader], []]), \
             mock.patch.object(cancel.linux_processes, 'read_stat', side_effect=[self.leader, FileNotFoundError()]), \
             mock.patch.object(cancel, '_process_token', return_value='a'), \
             mock.patch.object(cancel, '_signal', side_effect=ProcessLookupError()) as send:
            self.assertFalse(cancel.terminate_group(12, 34, 'a'))
            self.assertEqual(send.call_args_list, [mock.call(100, signal.SIGSTOP)])

    def test_exited_child_does_not_leave_verified_leader_stopped(self):
        stopped_leader = {**self.leader, 'state': 'T'}
        with mock.patch.object(cancel.linux_processes, 'group_snapshot',
                               side_effect=[[self.leader, self.child], [stopped_leader], []]), \
             mock.patch.object(cancel.linux_processes, 'read_stat', side_effect=[self.leader, self.child]), \
             mock.patch.object(cancel, '_process_token', return_value='a'), \
             mock.patch.object(cancel.time, 'sleep'), \
             mock.patch.object(cancel, '_signal', side_effect=[None, ProcessLookupError(), None]) as send:
            self.assertTrue(cancel.terminate_group(12, 34, 'a'))
        self.assertEqual(send.call_args_list, [mock.call(100, signal.SIGSTOP), mock.call(101, signal.SIGSTOP),
                                               mock.call(100, signal.SIGKILL)])

    def test_missing_environ_for_live_pidfd_still_refuses(self):
        with mock.patch.object(cancel.linux_processes, 'group_snapshot', return_value=[self.leader]), \
             mock.patch.object(cancel.linux_processes, 'read_stat', return_value=self.leader), \
             mock.patch.object(cancel, '_process_token', side_effect=FileNotFoundError()), \
             mock.patch.object(cancel, '_pidfd_exited', return_value=False), \
             mock.patch.object(cancel, '_signal') as send:
            with self.assertRaises(FileNotFoundError):
                cancel.terminate_group(12, 34, 'a')
            send.assert_not_called()

    def test_inaccessible_snapshot_never_signals(self):
        with mock.patch.object(cancel.linux_processes, 'group_snapshot', side_effect=PermissionError('synthetic')), \
             mock.patch.object(cancel, '_signal') as send:
            with self.assertRaises(PermissionError):
                cancel.terminate_group(12, 34, 'a')
        send.assert_not_called()

    def test_wrong_token_never_signals(self):
        with mock.patch.object(cancel.linux_processes, 'read_stat', return_value=self.child), \
             mock.patch.object(cancel.linux_processes, 'group_snapshot', return_value=[self.child]), \
             mock.patch.object(cancel, '_process_token', return_value='other'), \
             mock.patch.object(cancel, '_signal') as send:
            with self.assertRaises(cancel.CancellationError):
                cancel.terminate_group(12, 34, 'a')
        send.assert_not_called()


@unittest.skipUnless(sys.platform == 'linux' and hasattr(os, 'pidfd_open') and
                     hasattr(signal, 'pidfd_send_signal'), 'Linux pidfd required')
class RealSyntheticGroupTests(unittest.TestCase):
    def test_pidfd_readiness_distinguishes_live_and_exited_child(self):
        child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        fd = os.pidfd_open(child.pid, 0)
        try:
            self.assertFalse(cancel._pidfd_exited(fd))
            child.terminate()
            child.wait(timeout=10)
            self.assertTrue(cancel._pidfd_exited(fd))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            os.close(fd)

    def test_real_child_exit_during_identity_and_stop_is_safe(self):
        for stage in ('stat', 'environ', 'stop'):
            with self.subTest(stage=stage):
                child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, start_new_session=True,
                                         env=dict(os.environ, RUS_TRANSCRIBER_QUEUE_TOKEN='a'))
                real_open, real_token, real_signal = os.pidfd_open, cancel._process_token, cancel._signal
                try:
                    identity = cancel.linux_processes.read_stat(child.pid)
                    def finish_child():
                        child.terminate()
                        child.wait(timeout=10)
                    def open_race(pid, flags):
                        fd = real_open(pid, flags)
                        if stage == 'stat' and pid == child.pid:
                            finish_child()
                        return fd
                    def token_race(pid):
                        if stage == 'environ' and pid == child.pid:
                            finish_child()
                        return real_token(pid)
                    def signal_race(fd, sig):
                        if stage == 'stop' and sig == signal.SIGSTOP:
                            finish_child()
                        return real_signal(fd, sig)
                    with mock.patch.object(os, 'pidfd_open', side_effect=open_race), \
                         mock.patch.object(cancel, '_process_token', side_effect=token_race), \
                         mock.patch.object(cancel, '_signal', side_effect=signal_race):
                        self.assertFalse(cancel.terminate_group(child.pid, identity['started'], 'a'))
                    self.assertIsNotNone(child.poll())
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=10)

    def test_cancellation_after_synthetic_leader_exits(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / 'child.pid'
            code = ("import pathlib,subprocess,sys; "
                    "p=subprocess.Popen([sys.executable,'-B','-c','import time; time.sleep(60)']); "
                    "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); sys.stdin.read()")
            worker = subprocess.Popen([sys.executable, '-B', '-c', code, str(marker)],
                                      stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True,
                                      env=dict(os.environ, RUS_TRANSCRIBER_QUEUE_TOKEN='a'))
            child_handle = None
            try:
                deadline = time.monotonic() + 10
                while not marker.exists() and time.monotonic() < deadline:
                    if worker.poll() is not None:
                        self.fail('synthetic leader exited early')
                    time.sleep(0.02)
                self.assertTrue(marker.exists())
                child_pid = int(marker.read_text())
                child_handle = os.pidfd_open(child_pid, 0)
                leader = cancel.linux_processes.read_stat(worker.pid)
                worker.stdin.close()
                worker.wait(timeout=10)
                self.assertTrue(cancel.terminate_group(worker.pid, leader['started'], 'a'))
                self.assertEqual(cancel.linux_processes.group_snapshot(worker.pid, worker.pid), [])
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.wait(timeout=10)
                if not worker.stdin.closed:
                    worker.stdin.close()
                if child_handle is not None:
                    try:
                        signal.pidfd_send_signal(child_handle, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    os.close(child_handle)

    def test_cancellation_terminates_worker_and_child(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / 'child.pid'
            code = ("import pathlib,subprocess,sys,time; "
                    "p=subprocess.Popen([sys.executable,'-B','-c','import time; time.sleep(60)']); "
                    "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(60)")
            worker = subprocess.Popen([sys.executable, '-B', '-c', code, str(marker)],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True,
                                      env=dict(os.environ, RUS_TRANSCRIBER_QUEUE_TOKEN='a'))
            try:
                deadline = time.monotonic() + 10
                while not marker.exists() and time.monotonic() < deadline:
                    if worker.poll() is not None:
                        self.fail('synthetic worker exited early')
                    time.sleep(0.02)
                self.assertTrue(marker.exists())
                child_pid = int(marker.read_text())
                leader = cancel.linux_processes.read_stat(worker.pid)
                child = cancel.linux_processes.read_stat(child_pid)
                self.assertEqual((child['group'], child['session']), (worker.pid, worker.pid))
                cancel.terminate_group(worker.pid, leader['started'], 'a')
                worker.wait(timeout=10)
                self.assertEqual(cancel.linux_processes.group_snapshot(worker.pid, worker.pid), [])
            finally:
                if worker.poll() is None:
                    os.killpg(worker.pid, signal.SIGKILL)
                    worker.wait(timeout=10)



if __name__ == '__main__':
    unittest.main()
