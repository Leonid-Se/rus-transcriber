"""Linux queue launch handshake. No task is launched until its claim is confirmed."""
import argparse
import json
import os
from pathlib import Path
import sys

import linux_processes
import linux_queue_fs
import linux_queue_journal
import queue_state

HERE = Path(__file__).resolve().parent
_ALLOWED = frozenset(('worker.py', 'bench.py'))


def command(job_id, request, jobs):
    linux_queue_journal.validate_job_id(job_id)
    if not isinstance(request, dict) or request.get('script') not in _ALLOWED:
        raise ValueError('unsupported queued script')
    source, args = request.get('source'), request.get('args')
    if (not isinstance(source, str) or not Path(source).is_absolute() or chr(0) in source
            or not isinstance(args, list) or len(args) > 256):
        raise ValueError('invalid queued request')
    if any(not isinstance(arg, str) or chr(0) in arg or
           (arg.startswith('--') and '--status'.startswith(arg.split('=', 1)[0])) for arg in args):
        raise ValueError('invalid queued arguments')
    return [sys.executable, '-B', str(HERE / request['script']), source,
            '--status', str(Path(jobs) / (job_id + '.json')), *args]


def prepare_launch(journal, job_id, token, jobs, pid, started):
    """Publish the process identity while holding the same lock as cancellation."""
    with journal._lock():
        state, number = journal._read_events(job_id)
        if not state or state.get('state') != 'starting' or state.get('token') != token:
            raise ValueError('queue claim is no longer active')
        cmd = command(job_id, state['request'], jobs)
        status_fd = linux_queue_fs.open_existing_file(journal.fd, job_id + '.json')
        with os.fdopen(status_fd, 'rb') as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024 or json.loads(raw.decode('utf-8')).get('state') != 'queued':
            raise ValueError('queued status is missing or invalid')
        event = {'kind': 'start', 'token': token, 'pid': pid, 'started': started}
        queue_state.apply_event(state, event)
        journal._append(job_id, number, event)
        try:
            linux_queue_fs.create_new_file(journal.fd, job_id + '.pid', f'{pid} {started}'.encode('ascii'))
        except BaseException:
            journal._append(job_id, number + 1, {'kind': 'finish', 'token': token, 'result': 'error'})
            raise
        return cmd


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--jobs-dir', required=True)
    parser.add_argument('--job-id', required=True)
    parser.add_argument('--token', required=True)
    args = parser.parse_args(argv)
    linux_queue_journal.validate_job_id(args.job_id)
    import buildinfo
    buildinfo.verify_application_start(HERE)
    expected = buildinfo.application_data_directory(HERE).resolve()
    if Path(args.data_dir).absolute() != expected or Path(args.jobs_dir).absolute() != expected / 'jobs':
        raise ValueError('runner data directory mismatch')
    fd = linux_queue_fs.open_queue(args.data_dir, args.jobs_dir)
    try:
        journal = linux_queue_journal.EventJournal(fd)
        identity = linux_processes.read_stat(os.getpid())
        cmd = prepare_launch(journal, args.job_id, args.token, args.jobs_dir,
                             identity['pid'], identity['started'])
        try:
            os.environ['RUS_TRANSCRIBER_QUEUE_TOKEN'] = args.token
            os.execv(sys.executable, cmd)
        except OSError:
            journal.transition(args.job_id, {'kind': 'finish', 'token': args.token, 'result': 'error'})
            raise
    finally:
        os.close(fd)


if __name__ == '__main__':
    sys.exit(main())
