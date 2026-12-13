"""Linux clone queue smoke test on synthetic data; no model downloads."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import linux_queue_fs


@unittest.skipUnless(sys.platform == 'linux', 'Linux queue integration')
class LinuxQueueEndToEndTests(unittest.TestCase):
    def test_worker_without_token_fails_offline_and_dispatcher_exits(self):
        root = Path(tempfile.mkdtemp(prefix='rt-queue-e2e-'))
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
        audio = root / 'synthetic.wav'
        audio.write_bytes(b'not real audio')
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
                   HF_HOME=str(cache / 'hf'), TORCH_HOME=str(cache / 'torch'), HF_TOKEN='',
                   HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', PYTHONDONTWRITEBYTECODE='1',
                   PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
        script = r"""
import fcntl, json, os, sys, time
from pathlib import Path
import core, linux_queue_fs
root = Path(sys.argv[1])
job = core.launch('worker.py', [], root / 'synthetic.wav', 'transcribe')
deadline = time.monotonic() + 40
while time.monotonic() < deadline:
    result = core.job_status(job)
    if result and result.get('state') in ('done', 'error', 'cancelled'):
        break
    time.sleep(0.1)
else:
    raise RuntimeError('queue job did not finish')
if result.get('state') != 'error' or 'HF_TOKEN' not in result.get('error', ''):
    raise RuntimeError('unexpected synthetic job result: ' + json.dumps(result, ensure_ascii=False))
fd = linux_queue_fs.open_queue(root / 'data', root / 'data' / 'jobs')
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
print('synthetic offline queue check passed')
"""
        success = False
        try:
            result = subprocess.run([sys.executable, '-B', '-c', script, str(root)], env=env,
                                    capture_output=True, text=True, timeout=70)
            self.assertEqual(result.returncode, 0, result.stdout + '\n' + result.stderr + '\nSandbox: ' + str(root))
            self.assertIn('synthetic offline queue check passed', result.stdout)
            success = True
        finally:
            if success:
                shutil.rmtree(root)
            else:
                print('Failed queue sandbox retained:', root, file=sys.stderr)

    def test_corrupt_event_keeps_slot_but_independent_worker_completes(self):
        root = Path(tempfile.mkdtemp(prefix='rt-corrupt-e2e-'))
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
import os, sys, time
from pathlib import Path
import core, linux_queue_control, settings
root = Path(sys.argv[1])
data, jobs = root / 'data', root / 'data' / 'jobs'
settings.update(max_heavy_jobs=2)
bad = jobs / '20260101-000001-tabcde.00000000.event'
bad.write_bytes(b'{synthetic invalid event')
job = core.launch('worker.py', [], root / 'synthetic.wav', 'transcribe')
deadline = time.monotonic() + 40
while time.monotonic() < deadline:
    state = linux_queue_control.status(data, jobs, job)
    if state and state['state'] in ('done', 'error', 'cancelled', 'interrupted'):
        break
    time.sleep(0.1)
else:
    raise RuntimeError('independent worker did not finish')
status = core.job_status(job)
if state['state'] != 'error' or not status or 'HF_TOKEN' not in status.get('error', ''):
    raise RuntimeError('unexpected worker result: ' + repr((state, status)))
if type(state.get('pid')) is not int or state['pid'] <= 0:
    raise RuntimeError('independent worker process was not recorded in journal')
if bad.read_bytes() != b'{synthetic invalid event':
    raise RuntimeError('corrupted event changed')
if sorted(jobs.glob('20260101-000001-tabcde.*.event')) != [bad]:
    raise RuntimeError('unverified task was claimed')
print('independent worker completed with corrupt event preserved')
"""
        success = False
        try:
            result = subprocess.run([sys.executable, '-B', '-c', script, str(root)], env=env,
                                    capture_output=True, text=True, timeout=70)
            self.assertEqual(result.returncode, 0, result.stdout + '\n' + result.stderr + '\nSandbox: ' + str(root))
            self.assertIn('independent worker completed with corrupt event preserved', result.stdout)
            success = True
        finally:
            if success:
                shutil.rmtree(root)
            else:
                print('Failed queue sandbox retained:', root, file=sys.stderr)

if __name__ == '__main__':
    unittest.main()
