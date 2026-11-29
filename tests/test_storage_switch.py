"""У-2б: выключатель файлового режима хранения. Записи хранятся только в базе.

- умолчание `recording_backend` — `sqlite`; прежнее `legacy_files` в config.json читается как `sqlite` и даёт одну
  строку предупреждения в самопроверке и `get_settings` (В-1 а);
- `settings.set_recording_backend("legacy_files")` отказывает, config.json не меняется (В-2 а);
- `recordings.open_for_document` больше не отдаёт `(None, None)`: базы нет — StorageError, путь не в базе — Conflict
  с подсказкой переадресации;
- «установщик на пустой папке данных»: `rt.py db-init` в пустой папке создаёт базу и пишет ключ `sqlite` явно.

Всё на синтетике во временной папке; настоящая папка данных не задевается.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import paths
import recordings
import settings
import storage

ROOT = Path(__file__).resolve().parent.parent


class Isolated(unittest.TestCase):
    """Своя папка данных: config.json и база — во временной папке теста."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="storage-switch-")
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name) / "data"
        self.data.mkdir()
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, value in (("DATA_DIR", self.data), ("CONFIG_FILE", self.data / "config.json"),
                            ("STATE_DB", self.data / "state.sqlite3")):
            stack.enter_context(mock.patch.object(paths, name, value))
        self.config = self.data / "config.json"
        self.db = self.data / "state.sqlite3"

    def write_config(self, payload):
        self.config.write_text(json.dumps(payload), encoding="utf-8")


class BackendSettingTests(Isolated):
    def test_default_without_config_is_sqlite(self):
        self.assertFalse(self.config.exists())
        self.assertEqual(settings.recording_backend(), "sqlite")
        self.assertEqual(settings.DEFAULTS["recording_backend"], "sqlite")
        self.assertIsNone(settings.recording_backend_warning())

    def test_legacy_files_reads_as_sqlite_with_one_warning(self):
        self.write_config({"recording_backend": "legacy_files"})
        self.assertEqual(settings.recording_backend(), "sqlite")
        warning = settings.recording_backend_warning()
        self.assertIn("больше не поддерживается", warning)
        self.assertIn("legacy-read", warning)
        self.write_config({"recording_backend": "sqlite"})
        self.assertIsNone(settings.recording_backend_warning())

    def test_wrong_value_is_still_refused(self):
        self.write_config({"recording_backend": "other"})
        with self.assertRaises(ValueError):
            settings.recording_backend()

    def test_set_legacy_files_is_refused_and_config_unchanged(self):
        for before in (None, {"recording_backend": "sqlite", "asr_device": "GPU"}):
            with self.subTest(before=before):
                if before is None:
                    self.config.unlink(missing_ok=True)
                else:
                    self.write_config(before)
                raw = self.config.read_bytes() if self.config.exists() else None
                with self.assertRaises(ValueError) as caught:
                    settings.set_recording_backend("legacy_files")
                self.assertIn("больше не поддерживается", str(caught.exception))
                self.assertEqual(self.config.read_bytes() if self.config.exists() else None, raw)

    def test_set_sqlite_writes_key_explicitly(self):
        recordings.initialize_store(self.db, display_name="").close()
        settings.set_recording_backend("sqlite")
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["recording_backend"], "sqlite")

    def test_settings_info_and_selfcheck_show_the_warning(self):
        import core
        import selfcheck
        self.write_config({"recording_backend": "legacy_files"})
        info = core.settings_info()
        self.assertEqual(info["recording_backend"], "sqlite")
        self.assertEqual(info["recording_backend_warning"], settings.LEGACY_BACKEND_WARNING)
        report = selfcheck.run_storage()
        self.assertIn(settings.LEGACY_BACKEND_WARNING, report["warnings"])
        self.assertTrue(any("legacy_files" in label for label in report["labels"]))
        self.write_config({"recording_backend": "sqlite"})
        self.assertNotIn("recording_backend_warning", core.settings_info())
        self.assertNotIn(settings.LEGACY_BACKEND_WARNING, selfcheck.run_storage()["warnings"])


class OpenForDocumentTests(Isolated):
    def old_transcript(self):
        document = self.data / "old.transcript.json"
        document.write_text(json.dumps({"segments": []}), encoding="utf-8")   # без пометки storage_backend
        return document

    def test_no_database_is_storage_error_not_file_mode(self):
        document = self.old_transcript()
        with self.assertRaises(storage.StorageError) as caught:
            recordings.open_for_document(document)
        self.assertNotIsInstance(caught.exception, storage.Conflict)
        self.assertIn("legacy-read", str(caught.exception))          # S281-2: общий текст отказа
        with self.assertRaises(storage.StorageError):
            recordings.read_review_pack_state(document)

    def test_path_outside_database_is_conflict_with_redirect_hint(self):
        recordings.initialize_store(self.db, display_name="").close()
        document = self.old_transcript()
        with self.assertRaises(storage.Conflict) as caught:
            recordings.open_for_document(document)
        self.assertIn("not registered", str(caught.exception))
        self.assertIn("не перенесена в базу", str(caught.exception))       # подсказка find_migrated
        with self.assertRaises(storage.Conflict):
            recordings.read_review_pack_state(document)


class LegacyFilesHintWithoutDatabaseTests(Isolated):
    """S281-1: базы нет — экран (список записей и конфликтов) называет старые файлы и `rt.py legacy-read`, хотя
    `recording_backend()` теперь всегда `sqlite` (раньше подсказка зависела от `legacy_files`)."""

    def test_screen_lists_name_legacy_read_when_database_is_missing(self):
        import core_conflicts
        import core_screen
        for payload in (None, {"recording_backend": "legacy_files"}, {"recording_backend": "sqlite"}):
            with self.subTest(config=payload):
                if payload is None:
                    self.config.unlink(missing_ok=True)
                else:
                    self.write_config(payload)
                listed = core_screen.recording_list()
                self.assertFalse(listed["available"])
                self.assertIn("Базы записей ещё нет", listed["reason"])
                self.assertIn("rt.py legacy-read", listed["reason"])
                conflicts = core_conflicts.list_all_conflicts()
                self.assertFalse(conflicts["available"])
                self.assertIn("rt.py legacy-read", conflicts["reason"])
                self.assertNotIn("перезаписывает", conflicts["reason"])   # файлового режима записи больше нет
        self.assertFalse(self.db.exists())


class InstallerOnEmptyDataDirTests(unittest.TestCase):
    """Как зовёт install.ps1: `rt.py db-init` отдельным процессом в пустой папке данных без config.json."""

    def run_db_init(self, data, temp, *args):
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), TEMP=temp, TMP=temp,
                   PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, "-B", str(ROOT / "rt.py"), "db-init", *args], cwd=ROOT, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

    def test_installer_on_empty_data_dir_creates_store_and_writes_key(self):
        with tempfile.TemporaryDirectory(prefix="storage-switch-rt-") as temp:
            data = Path(temp) / "data"
            run = self.run_db_init(data, temp)
            self.assertEqual(run.returncode, 0, run.stdout[-2000:] + run.stderr[-2000:])
            report = json.loads(run.stdout)
            self.assertEqual((report["case"], report["ok"], report["recording_backend"]), ("created", True, "sqlite"))
            self.assertIn("rt.py legacy-read", report["message"])     # S281-1: новая база — про старые файлы
            self.assertTrue((data / "state.sqlite3").is_file())
            # ключ записан явно, хотя совпадает с умолчанием: по нему следующий db-init узнает потерю базы
            self.assertEqual(json.loads((data / "config.json").read_text(encoding="utf-8"))["recording_backend"],
                             "sqlite")
            (data / "state.sqlite3").rename(data / "lost.sqlite3")
            for name in ("state.sqlite3-wal", "state.sqlite3-shm"):
                (data / name).unlink(missing_ok=True)
            run = self.run_db_init(data, temp)
            self.assertEqual(run.returncode, 1, run.stderr[-2000:])
            self.assertEqual(json.loads(run.stdout)["case"], "error")
            self.assertFalse((data / "state.sqlite3").exists())

    def test_installer_check_on_empty_data_dir_says_created(self):
        with tempfile.TemporaryDirectory(prefix="storage-switch-rt-") as temp:
            data = Path(temp) / "data"
            run = self.run_db_init(data, temp, "--check")
            self.assertEqual(run.returncode, 0, run.stdout[-2000:] + run.stderr[-2000:])
            report = json.loads(run.stdout)
            self.assertEqual(report["case"], "created")
            self.assertIn("rt.py legacy-read", report["message"])
            self.assertFalse((data / "state.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
