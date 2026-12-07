"""Раздел runtime самопроверки: версии Python и SQLite, частный runtime программы, предупреждения (наблюдение за переходом)."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import selfcheck  # noqa: E402

REAL_MINOR = tuple(sys.version_info[:2])
SQLITE_DLL_PARTS = ("Library", "bin", "sqlite3.dll")
SQLITE_DLL_HASH = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


class RunRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="rt-sc-")
        self.addCleanup(self.home.cleanup)
        self.here = Path(self.home.name)

    def run_runtime(self, minor=REAL_MINOR, sqlite_version=None, base_prefix=None, loaded_dll=None):
        expected = (minor, sqlite_version or sqlite3.sqlite_version, SQLITE_DLL_PARTS, SQLITE_DLL_HASH)
        with mock.patch.object(selfcheck, "HERE", self.here), \
                mock.patch.object(selfcheck, "_runtime_expectations", return_value=expected), \
                mock.patch.object(selfcheck, "_loaded_sqlite_dll", return_value=loaded_dll), \
                mock.patch.object(sys, "base_prefix", base_prefix or sys.base_prefix):
            return selfcheck.run_runtime()

    def test_reports_versions_and_wal_reset_status(self):
        r = self.run_runtime()
        self.assertEqual(r["sqlite"], sqlite3.sqlite_version)
        self.assertEqual(r["python"].split(".")[:2], [str(REAL_MINOR[0]), str(REAL_MINOR[1])])
        self.assertIs(r["wal_reset_fixed"], selfcheck.wal_reset_fixed(sqlite3.sqlite_version))
        self.assertEqual(r["expected"], {"python": "%d.%d" % REAL_MINOR, "sqlite": sqlite3.sqlite_version})
        self.assertEqual(r["warnings"], [])      # версии совпали, .venv в «папке программы» нет

    def test_other_python_minor_warns(self):
        r = self.run_runtime(minor=(REAL_MINOR[0], REAL_MINOR[1] + 1))
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("Python", r["warnings"][0])
        self.assertIn("частного runtime", r["warnings"][0])

    def test_other_sqlite_warns(self):
        r = self.run_runtime(sqlite_version="0.0.1")
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn(sqlite3.sqlite_version, r["warnings"][0])
        self.assertIn("0.0.1", r["warnings"][0])

    def test_private_runtime_is_detected_by_base_prefix(self):
        (self.here / "runtime").mkdir()
        (self.here / ".venv").mkdir()
        inside = self.run_runtime(base_prefix=str(self.here / "runtime"))
        self.assertTrue(inside["private_runtime"])
        self.assertEqual(inside["warnings"], [])
        outside = self.run_runtime()
        self.assertFalse(outside["private_runtime"])
        self.assertEqual(len(outside["warnings"]), 1)           # .venv есть, а Python не из runtime
        self.assertIn("не на частном Python", outside["warnings"][0])

    def test_clone_without_venv_does_not_warn_about_runtime(self):
        self.assertFalse(self.run_runtime()["private_runtime"])
        self.assertEqual(self.run_runtime()["warnings"], [])

    def test_expected_loaded_dll_uses_the_manifest_path(self):
        runtime = self.here / "runtime"
        dll = runtime.joinpath(*SQLITE_DLL_PARTS)
        dll.parent.mkdir(parents=True)
        dll.write_bytes(b"abc")
        r = self.run_runtime(base_prefix=str(runtime), loaded_dll=dll)
        self.assertEqual(r["sqlite_dll_sha256"], SQLITE_DLL_HASH)
        self.assertEqual(r["warnings"], [])
        dll.write_bytes(b"changed")
        r = self.run_runtime(base_prefix=str(runtime), loaded_dll=dll)
        self.assertIn("Хэш загруженной SQLite не совпадает", r["warnings"][0])

    def test_hash_of_a_file_that_was_not_loaded_is_not_reported(self):
        runtime = self.here / "runtime"
        dll = runtime.joinpath(*SQLITE_DLL_PARTS)
        dll.parent.mkdir(parents=True)
        dll.write_bytes(b"abc")
        r = self.run_runtime(base_prefix=str(runtime), loaded_dll=self.here / "sqlite3.dll")
        self.assertIsNone(r["sqlite_dll_sha256"])
        self.assertIn("Загружена SQLite из неожиданного пути", r["warnings"][0])

class RunSectionTests(unittest.TestCase):
    def test_runtime_section_is_added_and_warnings_do_not_change_ok(self):
        with mock.patch.object(selfcheck, "_runtime_expectations", return_value=(REAL_MINOR, "0.0.1", SQLITE_DLL_PARTS, SQLITE_DLL_HASH)):
            r = selfcheck.run(tests=False, repo=False, morph=False, storage=False, database=False)
        self.assertTrue(r["ok"])
        self.assertTrue(r["runtime"]["warnings"])
        self.assertIn("runtime.warnings", r["summary"])

    def test_clean_runtime_leaves_summary_alone(self):
        expected = (REAL_MINOR, sqlite3.sqlite_version, SQLITE_DLL_PARTS, SQLITE_DLL_HASH)
        with mock.patch.object(selfcheck, "_runtime_expectations", return_value=expected), \
                mock.patch.object(selfcheck, "HERE", Path(tempfile.gettempdir()) / "rt-no-such-program"):
            r = selfcheck.run(tests=False, repo=False, morph=False, storage=False, database=False)
        self.assertEqual(r["runtime"]["warnings"], [])
        self.assertEqual(r["summary"], "всё в порядке")

    def test_runtime_can_be_switched_off_and_a_failure_does_not_break_the_check(self):
        r = selfcheck.run(tests=False, repo=False, morph=False, storage=False, database=False, runtime=False)
        self.assertNotIn("runtime", r)
        with mock.patch.object(selfcheck, "run_runtime", side_effect=RuntimeError("сбой")):
            r = selfcheck.run(tests=False, repo=False, morph=False, storage=False, database=False)
        self.assertTrue(r["ok"])
        self.assertIn("сбой", r["runtime"]["error"])
        self.assertEqual(r["runtime"]["warnings"], [])


if __name__ == "__main__":
    unittest.main()
