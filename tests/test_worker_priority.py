"""Synthetic and subprocess tests of optional worker scheduling priority."""
import ctypes
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from tests import support_isolated_data

import settings
import worker_priority


class WorkerPriorityTests(unittest.TestCase):
    def test_default_does_not_change_priority(self):
        self.assertFalse(settings.DEFAULTS['worker_background'])
        with mock.patch.object(worker_priority.os, 'nice', create=True) as nice:
            worker_priority.apply_background_priority(False)
        nice.assert_not_called()

    def test_cpu_percent_setting_validation(self):
        self.assertEqual(settings.DEFAULTS['cpu_budget_percent'], 85)
        for value in (1, 85, 100):
            self.assertTrue(settings._valid_config_value('cpu_budget_percent', value))
        for value in (0, 101, True, 2.5, '100'):
            self.assertFalse(settings._valid_config_value('cpu_budget_percent', value))

    def test_linux_nice_and_errors(self):
        with mock.patch.object(worker_priority.sys, 'platform', 'linux'), \
             mock.patch.object(worker_priority.os, 'nice', create=True) as nice:
            worker_priority.apply_background_priority(True)
            nice.assert_called_once_with(10)
            nice.side_effect = PermissionError('synthetic')
            with self.assertRaises(PermissionError):
                worker_priority.apply_background_priority(True)

    def test_windows_class_and_errors(self):
        kernel = mock.MagicMock()
        kernel.GetCurrentProcess.return_value = 123
        kernel.SetPriorityClass.return_value = 1
        with mock.patch.object(worker_priority.sys, 'platform', 'win32'), \
             mock.patch.object(worker_priority.os, 'name', 'nt'), \
             mock.patch.object(ctypes, 'WinDLL', return_value=kernel, create=True), \
             mock.patch.object(ctypes, 'get_last_error', return_value=5, create=True):
            worker_priority.apply_background_priority(True)
            kernel.SetPriorityClass.assert_called_once_with(123, 0x4000)
            kernel.SetPriorityClass.return_value = 0
            with self.assertRaises(OSError):
                worker_priority.apply_background_priority(True)

    @unittest.skipUnless(sys.platform == 'linux' or os.name == 'nt', 'unsupported platform')
    def test_child_inherits_background_priority(self):
        if os.name == 'nt':
            query = ("import ctypes; k=ctypes.WinDLL('kernel32'); "
                     "k.GetCurrentProcess.restype=ctypes.c_void_p; "
                     "k.GetPriorityClass.argtypes=[ctypes.c_void_p]; "
                     "print(k.GetPriorityClass(k.GetCurrentProcess()))")
        else:
            query = 'import os; print(os.nice(0))'
        script = ("import json,os,subprocess,sys,worker_priority; "
                  "before=(os.nice(0) if sys.platform=='linux' else None); "
                  "worker_priority.apply_background_priority(True); "
                  "child=subprocess.check_output([sys.executable,'-B','-c',sys.argv[1]],text=True); "
                  "print(json.dumps([before,int(child.strip())]))")
        out = subprocess.check_output([sys.executable, '-B', '-c', script, query], text=True, timeout=15)
        before, child = json.loads(out)
        if os.name == 'nt':
            self.assertEqual(child, 0x4000)
        else:
            self.assertEqual(child, min(19, before + 10))


if __name__ == '__main__':
    unittest.main()
