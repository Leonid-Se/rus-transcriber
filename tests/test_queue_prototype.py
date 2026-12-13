"""Synthetic tests of queue-state transitions; no workers or real data."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support_queue_prototype import SyntheticQueue, synthetic_dispatch_pass
from tests import support_isolated_data

import core


class SyntheticQueueTests(unittest.TestCase):
    def test_submit_cancel_and_interrupted_claim(self):
        with tempfile.TemporaryDirectory() as d:
            q = SyntheticQueue(d)
            q.submit('a', {'value': 1})
            q.submit('b', {'value': 2})
            self.assertEqual(q.cancel('a'), 'cancelled')
            self.assertEqual(q.claim(), ('b', {'value': 2}))
            self.assertEqual(q.cancel('b'), 'starting')
            self.assertEqual(q.interrupt_starting('b'), 'interrupted')
            self.assertIsNone(q.claim())
            with self.assertRaises(FileExistsError):
                q.submit('a', {})
            with self.assertRaises(ValueError):
                q.submit('../escape', {})

    def test_dispatcher_starts_only_available_slots(self):
        with tempfile.TemporaryDirectory() as d:
            q = SyntheticQueue(d)
            for i in range(5):
                q.submit(str(i), {})
            children = []
            def spawn(job_id, payload):
                process = subprocess.Popen([sys.executable, '-B', '-c',
                                            'import sys; sys.stdin.read()', job_id],
                                           stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
                children.append(process)
                return process
            try:
                active = synthetic_dispatch_pass(q, {}, 2, spawn)
                self.assertEqual(len(active), 2)
                active = synthetic_dispatch_pass(q, active, 1, spawn)
                self.assertEqual(len(active), 2)
                self.assertEqual(len(children), 2)
                first, second = list(active.values())
                first.stdin.close()
                first.wait(timeout=10)
                active = synthetic_dispatch_pass(q, active, 1, spawn)
                self.assertEqual(len(active), 1)
                self.assertEqual(len(children), 2)
                second.stdin.close()
                second.wait(timeout=10)
                active = synthetic_dispatch_pass(q, active, 1, spawn)
                self.assertEqual(len(active), 1)
                self.assertEqual(len(children), 3)
            finally:
                for process in children:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=10)
                    if not process.stdin.closed:
                        process.stdin.close()

    def test_restart_classifies_process_identity_without_killing(self):
        with tempfile.TemporaryDirectory() as d:
            q = SyntheticQueue(d)
            for name in ('a', 'b', 'c'):
                q.submit(name, {})
                self.assertEqual(q.claim()[0], name)
            q.mark_running('a', 100, 11)
            q.mark_running('b', 200, 22)
            q.mark_running('c', 300, 33)
            recreated = SyntheticQueue(d)
            identity = mock.Mock(side_effect=lambda pid: {100: 11, 200: 99, 300: None}[pid])
            self.assertEqual(recreated.recover_running(identity, lambda pid: True),
                             {'a': 'live', 'b': 'stale', 'c': 'unknown'})
            self.assertIsNone(recreated.claim())

    def test_recreated_queue_detects_real_synthetic_process(self):
        with tempfile.TemporaryDirectory() as d:
            q = SyntheticQueue(d)
            q.submit('a', {})
            q.claim()
            process = subprocess.Popen([sys.executable, '-B', '-c', 'import sys; sys.stdin.read()'],
                                       stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                started = core.process_start_time(process.pid)
                if started is None:
                    self.skipTest('process start identity unavailable')
                q.mark_running('a', process.pid, started)
                restored = SyntheticQueue(d)
                self.assertEqual(restored.recover_running(core.process_start_time, core.alive), {'a': 'live'})
                self.assertIsNone(restored.claim())
                process.stdin.close()
                process.wait(timeout=10)
                self.assertEqual(restored.recover_running(core.process_start_time, core.alive), {'a': 'dead'})
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
                if not process.stdin.closed:
                    process.stdin.close()

    def test_failed_spawn_never_relaunches_claim_automatically(self):
        with tempfile.TemporaryDirectory() as d:
            q = SyntheticQueue(d)
            q.submit('a', {'value': 1})
            with self.assertRaises(OSError):
                synthetic_dispatch_pass(q, {}, 1, mock.Mock(side_effect=OSError('synthetic spawn error')))
            self.assertEqual(q.cancel('a'), 'interrupted')
            self.assertIsNone(q.claim())

    def test_failed_claim_leaves_request_queued(self):
        with tempfile.TemporaryDirectory() as d:
            q = SyntheticQueue(d)
            q.submit('a', {'value': 1})
            with mock.patch('support_queue_prototype.os.replace', side_effect=OSError('synthetic failure')):
                with self.assertRaises(OSError):
                    q.claim()
            self.assertEqual(list(Path(d).glob('.queue-*.tmp')), [])
            self.assertEqual(q.claim(), ('a', {'value': 1}))

    def test_cancel_and_claim_are_serialized(self):
        with tempfile.TemporaryDirectory() as d:
            q = SyntheticQueue(d)
            q.submit('a', {'value': 1})
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent))
            code = ("import json,sys; from support_queue_prototype import SyntheticQueue; "
                    "q=SyntheticQueue(sys.argv[1]); "
                    "print(json.dumps(q.claim() if sys.argv[2]=='claim' else q.cancel('a')))")
            workers = [subprocess.Popen([sys.executable, '-B', '-c', code, d, op], env=env,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                       for op in ('claim', 'cancel')]
            results = []
            try:
                for p in workers:
                    out, err = p.communicate(timeout=20)
                    self.assertEqual(p.returncode, 0, err.decode('utf-8', errors='replace'))
                    results.append(json.loads(out))
            finally:
                for p in workers:
                    if p.poll() is None:
                        p.kill()
                        p.communicate()
            self.assertIn(results, [[None, 'cancelled'], [['a', {'value': 1}], 'starting']])

    def test_competing_processes_claim_each_job_once(self):
        with tempfile.TemporaryDirectory() as d:
            q = SyntheticQueue(d)
            for i in range(8):
                q.submit(str(i), {'value': i})
            code = ('import json,sys; from support_queue_prototype import SyntheticQueue; '
                    'print(json.dumps(SyntheticQueue(sys.argv[1]).claim()))')
            env = dict(os.environ)
            env['PYTHONPATH'] = str(Path(__file__).resolve().parent)
            workers = [subprocess.Popen([sys.executable, '-B', '-c', code, d], env=env,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(12)]
            try:
                results = []
                for p in workers:
                    out, err = p.communicate(timeout=20)
                    self.assertEqual(p.returncode, 0, err.decode('utf-8', errors='replace'))
                    value = json.loads(out)
                    if value is not None:
                        results.append(value[0])
                self.assertEqual(sorted(results), [str(i) for i in range(8)])
                self.assertIsNone(q.claim())
            finally:
                for p in workers:
                    if p.poll() is None:
                        p.kill()
                        p.communicate()


if __name__ == '__main__':
    unittest.main()
