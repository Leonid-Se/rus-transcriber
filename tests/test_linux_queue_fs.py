"""Tests for read-only descriptor-based Linux queue primitives."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import linux_queue_fs


class LinuxQueueFsTests(unittest.TestCase):
    def test_accepts_only_visible_local_mount_types(self):
        content = '1 0 8:1 / / rw - ext4 /dev/a rw\n2 1 0:9 / /net rw - nfs host:/x rw\n'
        self.assertEqual(linux_queue_fs._mount_type(1, content), 'ext4')
        for number in (2, 3):
            with self.assertRaises(ValueError):
                linux_queue_fs._mount_type(number, content)
        with self.assertRaises(ValueError):
            linux_queue_fs._mount_type(1, content + content)

    def test_filename_validation_rejects_escape(self):
        for name in ('', '.', '..', '../job', 'a/b', 'x\x00y'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                linux_queue_fs.open_existing_file(-1, name)

    def test_create_rejects_bad_names_and_content_before_open(self):
        for name in ('', '../escape', 'x\x00y'):
            with self.assertRaises(ValueError):
                linux_queue_fs.create_new_file(-1, name, b'{}')
        for content in ('not bytes', b'x' * (1024 * 1024 + 1)):
            with self.assertRaises(ValueError):
                linux_queue_fs.create_new_file(-1, 'job', content)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux descriptor operations')
    def test_anchored_queue_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            data = root / 'data'
            jobs = data / 'jobs'
            jobs.mkdir(parents=True)
            (jobs / 'job.json').write_text('{}', encoding='utf-8')
            # Filesystem policy is tested separately; this synthetic temp may be overlay.
            with mock.patch.object(linux_queue_fs, '_mount_type'):
                fd = linux_queue_fs.open_queue(data, jobs)
                try:
                    file_fd = linux_queue_fs.open_existing_file(fd, 'job.json')
                    os.close(file_fd)
                    file_fd = linux_queue_fs.open_existing_file(fd, 'job.json', append=True)
                    os.write(file_fd, b' ')
                    os.close(file_fd)
                    self.assertEqual((jobs / 'job.json').read_bytes(), b'{} ')
                    linux_queue_fs.create_new_file(fd, 'request', b'{"state":"queued"}')
                    self.assertEqual((jobs / 'request').read_bytes(), b'{"state":"queued"}')
                    with self.assertRaises(FileExistsError):
                        linux_queue_fs.create_new_file(fd, 'request', b'other')
                    (jobs / 'link').symlink_to(jobs / 'job.json')
                    with self.assertRaises((OSError, ValueError)):
                        linux_queue_fs.open_existing_file(fd, 'link')
                    os.mkfifo(jobs / 'pipe')
                    with self.assertRaises(ValueError):
                        linux_queue_fs.open_existing_file(fd, 'pipe')
                    os.link(jobs / 'job.json', jobs / 'hardlink')
                    with self.assertRaises(ValueError):
                        linux_queue_fs.open_existing_file(fd, 'job.json')
                    (jobs / 'hardlink').unlink()
                    with mock.patch.object(linux_queue_fs, '_fd_mount_id', side_effect=[2, 1]):
                        with self.assertRaises(ValueError):
                            linux_queue_fs.open_existing_file(fd, 'job.json')
                finally:
                    os.close(fd)
            link = root / 'alias'
            link.symlink_to(data, target_is_directory=True)
            with mock.patch.object(linux_queue_fs, '_mount_type'), self.assertRaises(OSError):
                linux_queue_fs.open_queue(link, link / 'jobs')


if __name__ == '__main__':
    unittest.main()
