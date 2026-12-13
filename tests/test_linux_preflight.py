"""Synthetic checks for the read-only Linux preflight report."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import linux_preflight as preflight


class LinuxPreflightTests(unittest.TestCase):
    def test_incomplete_filesystem_evidence_never_reports_verified(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(preflight.linux_mounts, 'inspect_mounts', return_value=Path('/')):
                result = preflight._filesystem(Path(d) / 'not-created', 'synthetic')
            self.assertEqual(result['status'], 'not_verified')
            self.assertIsNotNone(result['free_bytes'])
            self.assertFalse((Path(d) / 'not-created').exists())

    def test_unknown_mount_is_reported_as_unverified(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(preflight.linux_mounts, 'inspect_mounts', side_effect=ValueError):
                result = preflight._filesystem(d, '')
            self.assertEqual(result['status'], 'not_verified')
            self.assertIsNone(result['mount_candidate'])
            self.assertIn('ValueError', result['reason'])

    def test_ffmpeg_missing_and_failure_are_reported(self):
        with mock.patch.object(preflight.shutil, 'which', return_value=None):
            self.assertFalse(preflight._ffmpeg()['available'])
        with mock.patch.object(preflight.shutil, 'which', return_value='synthetic-ffmpeg'), \
             mock.patch.object(preflight.subprocess, 'run', side_effect=OSError):
            self.assertFalse(preflight._ffmpeg()['available'])



if __name__ == '__main__':
    unittest.main()
