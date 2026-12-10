import os
import tempfile
from pathlib import Path
import unittest

import recordings
import voice_sources


class PathCaseTests(unittest.TestCase):
    def test_case_distinction_follows_platform(self):
        for compare in (recordings.same_location, voice_sources.same_path):
            with self.subTest(compare=compare.__name__):
                self.assertTrue(compare('/data/A.wav', '/data/A.wav'))
                self.assertEqual(compare('/data/A.wav', '/data/a.wav'), os.name == 'nt')

    @unittest.skipUnless(os.name == 'posix', 'case-sensitive filesystem required')
    def test_distinct_existing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            upper, lower = Path(tmp) / 'A.wav', Path(tmp) / 'a.wav'
            upper.write_bytes(b'upper')
            lower.write_bytes(b'lower')
            if upper.samefile(lower):
                self.skipTest('filesystem is case-insensitive')
            for compare in (recordings.same_location, voice_sources.same_path):
                with self.subTest(compare=compare.__name__):
                    self.assertFalse(compare(upper, lower))

if __name__ == '__main__':
    unittest.main()
