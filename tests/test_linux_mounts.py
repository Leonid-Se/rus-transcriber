import tempfile
import unittest
from pathlib import Path
from unittest import mock
import linux_mounts
from linux_mounts import inspect_mounts, validate_queue_mounts


class LinuxMountsTests(unittest.TestCase):
    def test_local_and_escaped_mountpoint(self):
        mounts = "1 0 8:1 / / rw - ext4 /dev/a rw\n2 1 8:2 / /disk\\040space rw - xfs /dev/b rw\n"
        self.assertEqual(str(inspect_mounts("/disk space/db", mounts)), "/disk space")

    def test_subtree_bind_and_shared_device_fail_closed(self):
        for mounts in (
            "1 0 8:1 /sub / rw - ext4 /dev/a rw\n",
            "1 0 8:1 / / rw - ext4 /dev/a rw\n2 1 8:1 / /bind rw - ext4 /dev/a rw\n",
        ):
            with self.subTest(mounts=mounts), self.assertRaises(ValueError):
                inspect_mounts("/db", mounts)

    def test_queue_rejects_mount_boundary_inside_jobs(self):
        root = "1 0 8:1 / / rw - ext4 /dev/a rw\n"
        self.assertEqual(str(validate_queue_mounts('/data', '/data/jobs', root)), '/')
        for extra in (
            "2 1 8:2 / /data/jobs rw - ext4 /dev/b rw\n",
            "2 1 8:2 / /data/jobs/slots rw - ext4 /dev/b rw\n",
            "2 1 0:4 / /data/jobs/slots rw - nfs server:/x rw\n",
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate_queue_mounts('/data', '/data/jobs', root + extra)
        with self.assertRaises(ValueError):
            validate_queue_mounts('/data', '/outside/jobs', root)

    def test_queue_directory_checks_links_before_use(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'
            jobs = data / 'jobs'
            jobs.mkdir(parents=True)
            (jobs / 'job.json').write_text('{}', encoding='utf-8')
            with mock.patch.object(linux_mounts.Path, 'read_text', return_value='synthetic'), \
                 mock.patch.object(linux_mounts, 'validate_queue_mounts'):
                self.assertEqual(linux_mounts.validate_queue_directory(data, jobs), jobs)
                link = jobs / 'link'
                try:
                    link.symlink_to(data, target_is_directory=True)
                except OSError:
                    self.skipTest('symbolic links unavailable')
                with self.assertRaises(ValueError):
                    linux_mounts.validate_queue_directory(data, jobs)

    def test_untrusted_or_ambiguous_mount_is_rejected(self):
        for mounts in (
            "1 0 0:1 / / rw - nfs host:/share rw\n",
            "1 0 0:1 / / rw - overlay overlay rw\n",
            "1 0 8:1 / / rw - ext4 /dev/a rw\n2 0 8:2 / / rw - xfs /dev/b rw\n",
            "1 0 not-a-device / / rw - ext4 /dev/a rw\n",
            "invalid\n",
            "",
        ):
            with self.subTest(mounts=mounts), self.assertRaises(ValueError):
                inspect_mounts("/db", mounts)


if __name__ == "__main__":
    unittest.main()
