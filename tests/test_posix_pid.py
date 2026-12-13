import unittest
from unittest import mock

from tests import support_isolated_data

import core


class PosixPidTests(unittest.TestCase):
    def test_permission_denied_is_not_called_dead(self):
        with mock.patch.object(core.os, "kill", side_effect=PermissionError), \
             mock.patch.object(core, "Path") as path:
            self.assertTrue(core._posix_alive(123))
        path.assert_not_called()

    def test_zombie_is_dead_but_unknown_state_is_conservative(self):
        with mock.patch.object(core.os, "kill") as kill, mock.patch.object(core, "Path") as path:
            path.return_value.read_text.return_value = "123 (synthetic) Z 1 2 3"
            self.assertFalse(core._posix_alive(123))
            path.return_value.read_text.return_value = "123 (synthetic) S 1 2 3"
            self.assertTrue(core._posix_alive(123))
            path.return_value.read_text.side_effect = OSError("unavailable")
            self.assertTrue(core._posix_alive(123))
        kill.assert_called_with(123, 0)

    def test_missing_and_invalid_process_are_dead(self):
        with mock.patch.object(core.os, "kill", side_effect=ProcessLookupError) as kill:
            self.assertFalse(core._posix_alive(123))
            self.assertFalse(core._posix_alive(-1))
        kill.assert_called_once_with(123, 0)


if __name__ == "__main__":
    unittest.main()
