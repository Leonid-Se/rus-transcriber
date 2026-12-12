"""Synthetic Linux process identity parsing tests; no process is signalled."""
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import linux_processes


def stat(pid=123, name='test ) name', state='S'):
    return f"{pid} ({name}) {state} 1 123 123 " + '0 ' * 15 + '999 0\n'


class LinuxProcessTests(unittest.TestCase):
    def test_proc_visibility_uses_opened_mount_not_first_proc_entry(self):
        mounts = (
            '10 1 0:10 / /proc rw - proc proc rw\n'
            '20 10 0:20 / /proc rw - proc proc rw,hidepid=invisible\n'
        )
        with mock.patch.object(Path, 'read_text', side_effect=['mnt_id:\t20\n', mounts]):
            with self.assertRaises(PermissionError):
                linux_processes._require_visible_proc(7)
        with mock.patch.object(Path, 'read_text', side_effect=['mnt_id:\t10\n', mounts]):
            linux_processes._require_visible_proc(7)

    def test_extracts_process_group_session_and_start_with_parentheses(self):
        record = linux_processes.parse_stat(stat())
        self.assertEqual(record, {'pid': 123, 'state': 'S', 'parent': 1, 'group': 123,
                                  'session': 123, 'started': 999})

    def test_rejects_malformed_or_invalid_identity(self):
        for value in ('', '1 (broken', '0 (x) S 1 1 1', stat(pid=-1), stat(state='bad')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                linux_processes.parse_stat(value)

    def test_process_name_need_not_be_ascii(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / '123'
            folder.mkdir()
            (folder / 'stat').write_bytes(stat(name='имя').encode('utf-8'))
            self.assertEqual(linux_processes.read_stat(123, Path(d))['started'], 999)

    def test_group_snapshot_selects_only_live_matching_members(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for pid, state in ((123, 'S'), (124, 'Z')):
                folder = root / str(pid)
                folder.mkdir()
                (folder / 'stat').write_text(stat(pid=pid, state=state), encoding='ascii')
            self.assertEqual([x['pid'] for x in linux_processes.group_snapshot(123, 123, root)], [123])
            self.assertEqual(linux_processes.group_snapshot(999, 123, root), [])

    def test_snapshot_ignores_zero_group_kernel_process(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for pid, value in ((2, stat(pid=2).replace(' 1 123 123 ', ' 0 0 0 ')), (123, stat())):
                folder = root / str(pid)
                folder.mkdir()
                (folder / 'stat').write_text(value, encoding='ascii')
            self.assertEqual([x['pid'] for x in linux_processes.group_snapshot(123, 123, root)], [123])
    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() != 0, 'unprivileged Linux required')
    def test_inaccessible_foreign_like_stat_rejects_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for pid in (123, 124):
                folder = root / str(pid)
                folder.mkdir()
                (folder / 'stat').write_text(stat(pid=pid), encoding='ascii')
            unreadable = root / '124' / 'stat'
            unreadable.chmod(0)
            try:
                with self.assertRaises(PermissionError):
                    linux_processes.group_snapshot(123, 123, root)
            finally:
                unreadable.chmod(0o600)

    def test_rejects_pid_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / '99'
            folder.mkdir()
            (folder / 'stat').write_text(stat(), encoding='ascii')
            with self.assertRaises(ValueError):
                linux_processes.read_stat(99, Path(d))


if __name__ == '__main__':
    unittest.main()
