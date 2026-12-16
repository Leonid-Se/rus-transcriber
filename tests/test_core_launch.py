"""Synthetic launch checks; subprocesses are mocked and paths are temporary."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support_isolated_data

import core


class CoreLaunchTests(unittest.TestCase):
    JOB_ID = "20261216-010203-tabcde"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = Path(self.tmp.name)
        patcher = mock.patch.object(core, "JOBS", self.jobs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def launch(self):
        return core.launch("worker.py", [], self.jobs / "source.wav", "transcribe", job_id=self.JOB_ID)

    def test_log_open_failure_removes_queued_status_and_propagates(self):
        error = OSError("synthetic log-open failure")
        with mock.patch.object(core.sys, "platform", "win32"), \
             mock.patch("builtins.open", side_effect=error):
            with self.assertRaisesRegex(OSError, "synthetic log-open failure"):
                self.launch()

        self.assertFalse((self.jobs / f"{self.JOB_ID}.json").exists())

    def test_popen_failure_removes_queued_status_and_propagates(self):
        error = OSError("synthetic process-launch failure")
        with mock.patch.object(core.sys, "platform", "win32"), \
             mock.patch.object(core.subprocess, "Popen", side_effect=error) as popen:
            with self.assertRaisesRegex(OSError, "synthetic process-launch failure"):
                self.launch()

        popen.assert_called_once()
        self.assertFalse((self.jobs / f"{self.JOB_ID}.json").exists())

    def test_successful_launch_keeps_queued_status_and_pid(self):
        process = mock.Mock(pid=12345)
        with mock.patch.object(core.sys, "platform", "win32"), \
             mock.patch.object(core.subprocess, "Popen", return_value=process) as popen, \
             mock.patch.object(core, "process_start_time", return_value=None), \
             mock.patch.object(core, "job_status", return_value={"state": "queued"}):
            self.assertEqual(self.launch(), self.JOB_ID)

        popen.assert_called_once()
        self.addCleanup(popen.call_args.kwargs["stdout"].close)
        self.assertEqual(json.loads((self.jobs / f"{self.JOB_ID}.json").read_text(encoding="utf-8"))["state"],
                         "queued")
        self.assertEqual((self.jobs / f"{self.JOB_ID}.pid").read_text(encoding="utf-8"), "12345")


if __name__ == "__main__":
    unittest.main()
