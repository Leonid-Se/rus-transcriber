"""Synthetic checks of test-data isolation across import orders."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class SupportIsolationTests(unittest.TestCase):
    def test_explicit_sandbox_is_preserved_in_both_import_orders(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'data'
            data.mkdir()
            env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), TEMP=d, TMP=d,
                       PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
            for script in (
                'import tests.support_isolated_data; import paths; print(paths.DATA_DIR)',
                'import paths; import tests.support_isolated_data; print(paths.DATA_DIR)',
            ):
                with self.subTest(script=script):
                    result = subprocess.run([sys.executable, '-B', '-c', script], env=env,
                                            capture_output=True, text=True, timeout=30, check=True)
                    self.assertEqual(Path(result.stdout.strip()), data.resolve())
