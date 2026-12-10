"""Linux clone queue capacity test, synthetic audio and no models."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import linux_queue_fs


@unittest.skipUnless(sys.platform == 'linux', 'Linux queue integration')
class LinuxQueueManyTests(unittest.TestCase):
    def test_waiting_jobs_and_limit_reduction_offline(self):
        root = Path(tempfile.mkdtemp(prefix='rt-queue-many-'))
        data, temp, cache = root / 'data', root / 'temp', root / 'cache'
        jobs = data / 'jobs'
        jobs.mkdir(parents=True)
        temp.mkdir()
        cache.mkdir()
        try:
            fd = linux_queue_fs.open_queue(data, jobs)
        except ValueError as exc:
            shutil.rmtree(root)
            self.skipTest('a confirmed local temporary filesystem is required: ' + str(exc))
        else:
            os.close(fd)
        (root / 'synthetic.wav').write_bytes(b'not real audio')
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
                   HF_HOME=str(cache / 'hf'), TORCH_HOME=str(cache / 'torch'), HF_TOKEN='',
                   HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', PYTHONDONTWRITEBYTECODE='1',
                   PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
        script = r"""
import fcntl, os, sys, time
from pathlib import Path
import core, jobslots, linux_queue_control, linux_queue_fs, settings
root = Path(sys.argv[1])
data, jobs = root / 'data', root / 'data' / 'jobs'
settings.update(max_heavy_jobs=2)
held = [jobslots.acquire(jobs, 2, job_id='synthetic-hold-1'),
        jobslots.acquire(jobs, 2, job_id='synthetic-hold-2')]
try:
    ids = [core.launch('worker.py', [], root / 'synthetic.wav', 'transcribe') for _ in range(8)]
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        states = [linux_queue_control.status(data, jobs, job)['state'] for job in ids]
        if states.count('running') == 2 and states.count('queued') == 6:
            break
        time.sleep(0.1)
    else:
        raise RuntimeError('queue did not reach 2 running and 6 waiting: ' + repr(states))
    if len(list(jobs.glob('*.pid'))) > 2:
        raise RuntimeError('waiting requests have unexpected processes')
    settings.update(max_heavy_jobs=1)
    held.pop().close()
    time.sleep(0.5)
    states = [linux_queue_control.status(data, jobs, job)['state'] for job in ids]
    if states.count('running') != 2 or states.count('queued') != 6:
        raise RuntimeError('job started despite an occupied reduced limit: ' + repr(states))
    held.pop().close()
    deadline = time.monotonic() + 80
    while time.monotonic() < deadline:
        states = [linux_queue_control.status(data, jobs, job)['state'] for job in ids]
        if all(state == 'error' for state in states):
            break
        time.sleep(0.2)
    else:
        raise RuntimeError('synthetic jobs did not finish offline: ' + repr(states))
finally:
    for lock in held:
        lock.close()
fd = linux_queue_fs.open_queue(data, jobs)
lock = linux_queue_fs.open_existing_file(fd, '.dispatcher.lock')
try:
    deadline = time.monotonic() + 15
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RuntimeError('dispatcher did not become idle')
            time.sleep(0.1)
finally:
    os.close(lock)
    os.close(fd)
print('synthetic offline queue capacity check passed')
"""
        success = False
        try:
            result = subprocess.run([sys.executable, '-B', '-c', script, str(root)], env=env,
                                    capture_output=True, text=True, timeout=150)
            self.assertEqual(result.returncode, 0, result.stdout + '\n' + result.stderr + '\nSandbox: ' + str(root))
            self.assertIn('synthetic offline queue capacity check passed', result.stdout)
            success = True
        finally:
            if success:
                shutil.rmtree(root)
            else:
                print('Failed queue sandbox retained:', root, file=sys.stderr)


if __name__ == '__main__':
    unittest.main()
