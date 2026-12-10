"""Read-only Linux environment report; it does not install or inspect recordings."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys

# Tools may be launched directly, with tools/ as sys.path[0].
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import linux_mounts
import resource_limits


def _ffmpeg():
    executable = shutil.which('ffmpeg')
    if not executable:
        return {'available': False, 'version': None}
    try:
        result = subprocess.run([executable, '-version'], capture_output=True, text=True,
                                timeout=5, check=True)
        return {'available': True, 'version': result.stdout.splitlines()[0]}
    except (OSError, subprocess.SubprocessError, IndexError):
        return {'available': False, 'version': None}


def _filesystem(path, mountinfo):
    path = Path(path).absolute()
    result = {'path': str(path), 'free_bytes': None, 'mount_candidate': None,
              'status': 'not_verified', 'reason': 'queue tree and backing device need verification; mount visibility is namespace-limited'}
    try:
        current = path
        while not current.exists() and current != current.parent:
            current = current.parent
        result['free_bytes'] = shutil.disk_usage(current).free
        result['mount_candidate'] = str(linux_mounts.inspect_mounts(current.resolve(), mountinfo))
    except (OSError, ValueError) as exc:
        result['reason'] = 'filesystem could not be assessed: ' + type(exc).__name__
    return result


def report(data, cache):
    try:
        mountinfo = Path('/proc/self/mountinfo').read_text(encoding='utf-8')
    except OSError:
        mountinfo = ''
    return {'timestamp_utc': datetime.now(timezone.utc).isoformat(),
            'platform': platform.platform(), 'machine': platform.machine(),
            'python': platform.python_version(), 'sqlite': sqlite3.sqlite_version,
            'sqlite_wal_fix': sqlite3.sqlite_version_info >= (3, 51, 3),
            'ffmpeg': _ffmpeg(), 'cpu': resource_limits.cpu_budget(), 'memory': resource_limits.memory_budget(),
            'data': _filesystem(data, mountinfo), 'cache': _filesystem(cache, mountinfo),
            'limits': ['filesystem safety, write permissions, process threads and model availability are not verified']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--cache-dir', required=True)
    args = parser.parse_args(argv)
    if sys.platform != 'linux':
        parser.error('Linux is required')
    print(json.dumps(report(args.data_dir, args.cache_dir), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
