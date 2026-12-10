"""Synthetic subprocess checks for job slot allocation."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import jobslots


_CHILD = r"""
import sys, time
from pathlib import Path
import jobslots
root, name, limit = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
limit = (lambda: int((root / 'limit').read_text())) if limit == 'live' else int(limit)
class Status:
    def set(self, **kw):
        (root / (name + '.waiting')).write_text('waiting')
f = jobslots.acquire(root, limit, status=Status(), job_id=name, poll=0.02)
(root / (name + '.started')).write_text('started')
while not (root / (name + '.stop')).exists():
    time.sleep(0.02)
f.close()
"""


class SlotAllocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.processes = []

    def tearDown(self):
        for p in self.processes:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)
            p.stdout.close()
            p.stderr.close()
        for attempt in range(20):
            try:
                self.tmp.cleanup()
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.1)

    def start(self, name, limit):
        p = subprocess.Popen([sys.executable, '-B', '-c', _CHILD, str(self.root), name, str(limit)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.processes.append(p)
        return p

    def wait_for(self, name):
        path = self.root / name
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if path.exists():
                return
            for p in self.processes:
                if p.poll() is not None and p.returncode:
                    self.fail(p.stderr.read().decode('utf-8', errors='replace'))
            time.sleep(0.02)
        self.fail('Timed out waiting for ' + name)

    def stop(self, name, p):
        (self.root / (name + '.stop')).touch()
        p.wait(timeout=10)
        self.assertEqual(p.returncode, 0)

    def test_lower_limit_counts_slots_outside_new_range(self):
        held = []
        for n in range(3):
            p = self.start('old' + str(n), 3)
            self.wait_for('old' + str(n) + '.started')
            held.append(p)
        waiting = self.start('new', 1)
        self.wait_for('new.waiting')
        for n in range(2):
            self.stop('old' + str(n), held[n])
            time.sleep(0.15)
            self.assertFalse((self.root / 'new.started').exists())
        self.stop('old2', held[2])
        self.wait_for('new.started')
        self.stop('new', waiting)

    def test_waiter_reads_lowered_live_limit(self):
        held = []
        for n in range(2):
            p = self.start('old' + str(n), 2)
            self.wait_for('old' + str(n) + '.started')
            held.append(p)
        (self.root / 'limit').write_text('2')
        waiting = self.start('new', 'live')
        self.wait_for('new.waiting')
        next_limit = self.root / 'limit.next'
        next_limit.write_text('1')
        next_limit.replace(self.root / 'limit')
        self.stop('old0', held[0])
        time.sleep(0.2)
        self.assertFalse((self.root / 'new.started').exists())
        self.stop('old1', held[1])
        self.wait_for('new.started')
        self.stop('new', waiting)

    def test_large_limit_does_not_create_all_possible_slots(self):
        p = self.start('large', 10**9)
        self.wait_for('large.started')
        self.assertEqual(len(list((self.root / 'slots').glob('slot*.lock'))), 1)
        self.stop('large', p)

    def test_setting_update_waits_for_slot_allocation(self):
        data = self.root / "data"
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data))
        script = ("import pathlib, sys, settings; "
                  "pathlib.Path(sys.argv[1]).touch(); settings.update(max_heavy_jobs=1)")
        with jobslots.file_lock(data / "jobs" / "slots" / "allocation.lock"):
            p = subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root / "writer.ready")],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.processes.append(p)
            self.wait_for("writer.ready")
            time.sleep(0.2)
            self.assertFalse((data / "config.json").exists())
        p.wait(timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr.read().decode('utf-8', errors='replace'))
        self.assertTrue((data / "config.json").exists())

    def test_unrelated_setting_does_not_wait_for_slot_allocation(self):
        data = self.root / "data"
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data))
        code = "import settings; settings.update(default_group='synthetic')"
        with jobslots.file_lock(data / "jobs" / "slots" / "allocation.lock"):
            p = subprocess.Popen([sys.executable, '-B', '-c', code], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.processes.append(p)
            p.wait(timeout=10)
            self.assertEqual(p.returncode, 0, p.stderr.read().decode('utf-8', errors='replace'))
        self.assertTrue((data / "config.json").exists())

    def test_concurrent_allocations_never_exceed_limit(self):
        processes = [self.start('job' + str(n), 2) for n in range(6)]
        end = time.monotonic() + 10
        while time.monotonic() < end:
            visible = len({p.stem for pattern in ('*.started', '*.waiting') for p in self.root.glob(pattern)})
            if visible >= len(processes):
                break
            time.sleep(0.02)
        self.assertEqual(visible, len(processes))
        started = sorted(self.root.glob('*.started'))
        self.assertEqual(len(started), 2)
        for marker in started:
            index = int(marker.stem[3:])
            self.stop('job' + str(index), processes[index])


if __name__ == '__main__':
    unittest.main()
