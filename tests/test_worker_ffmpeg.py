import unittest
from unittest import mock

from tests import support_isolated_data

import worker


class MissingFFmpegTests(unittest.TestCase):
    def test_platform_hint_does_not_require_soundfile(self):
        for name, expected in (("nt", "winget"), ("posix", "добавьте")):
            with self.subTest(platform=name), mock.patch.object(worker.os, "name", name):
                with mock.patch.object(worker.shutil, "which", return_value=None):
                    with self.assertRaisesRegex(RuntimeError, expected):
                        worker.load_audio("synthetic.wav")


if __name__ == "__main__":
    unittest.main()
