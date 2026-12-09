"""У-2б: выключатель файлового режима хранения. Записи хранятся только в базе.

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

import buildinfo
import paths
import recordings
import review_answers
import settings
import storage

ROOT = Path(__file__).resolve().parent.parent


def db_init_command(*args):
    """Команда rt.py db-init. В установленной копии рабочий вход rt.py сверяет папку данных с паспортом и
    останавливается на папке песочницы (проверка запуска — test_buildinfo); здесь проверяется логика db-init."""
    if buildinfo.installation_root(ROOT) == ROOT:
        return [sys.executable, "-B", str(ROOT / "rt.py"), "db-init", *args]
    return [sys.executable, "-B", "-c", "import sys; from install_database import db_init_cli; "
            "sys.exit(db_init_cli(sys.argv[1], sys.argv[2:]))", str(ROOT), *args]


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
    def test_db_init_marker_is_not_an_effective_setting(self):
        for value in ("legacy_files", "sqlite", "other"):
            with self.subTest(value=value):
                self.write_config({"recording_backend": value})
                before = self.config.read_bytes()
                self.assertNotIn("recording_backend", settings.load_config())
                self.assertEqual(self.config.read_bytes(), before)

    def test_saving_other_settings_keeps_db_init_marker(self):
        self.write_config({"recording_backend": "sqlite"})
        settings.update(asr_device="CPU")
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["recording_backend"], "sqlite")
        report = recordings.prepare_installation_store()
        self.assertFalse(report["ok"])
        self.assertIn("Восстановите базу из резерва", report["message"])
        self.assertFalse(self.db.exists())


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
        self.assertIn("программа не читает", str(caught.exception))          # S281-2: общий текст отказа
        with self.assertRaises(storage.StorageError):
            review_answers.read_pack_state(document)

    def test_path_outside_database_is_conflict_with_redirect_hint(self):
        recordings.initialize_store(self.db, display_name="").close()
        document = self.old_transcript()
        with self.assertRaises(storage.Conflict) as caught:
            recordings.open_for_document(document)
        self.assertIn("not registered", str(caught.exception))
        self.assertIn("не перенесена в базу", str(caught.exception))       # подсказка find_migrated
        with self.assertRaises(storage.Conflict):
            review_answers.read_pack_state(document)


class LegacyFilesHintWithoutDatabaseTests(Isolated):
    """S281-1: базы нет — экран (список записей и конфликтов) сообщает об отсутствии поддержки старых файлов, при любом старом значении ключа в настройках."""

    def test_screen_lists_mention_unsupported_legacy_files_when_database_is_missing(self):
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
                self.assertIn("программа не читает", listed["reason"])
                conflicts = core_conflicts.list_all_conflicts()
                self.assertFalse(conflicts["available"])
                self.assertIn("программа не читает", conflicts["reason"])
                self.assertNotIn("перезаписывает", conflicts["reason"])   # файлового режима записи больше нет
        self.assertFalse(self.db.exists())


class DbInitCommandTests(unittest.TestCase):
    def run_db_init(self, data, temp, *args):
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), TEMP=temp, TMP=temp,
                   PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        return subprocess.run(db_init_command(*args), cwd=ROOT, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

    def test_both_forms_refuse_missing_database_without_creating_data(self):
        with tempfile.TemporaryDirectory(prefix="storage-switch-rt-") as temp:
            data = Path(temp) / "data"
            for args in ((), ("--check",)):
                with self.subTest(args=args):
                    run = self.run_db_init(data, temp, *args)
                    self.assertEqual(run.returncode, 1, run.stderr[-2000:])
                    self.assertEqual(json.loads(run.stdout)["case"], "error")
                    self.assertFalse(data.exists())

    def test_existing_database_is_checked_and_preserved(self):
        with tempfile.TemporaryDirectory(prefix="storage-switch-rt-") as temp:
            data = Path(temp) / "data"
            from install_database import create_store

            database = create_store(data)
            before = database.read_bytes()
            run = self.run_db_init(data, temp, "--check")
            self.assertEqual(run.returncode, 0, run.stderr[-2000:])
            self.assertEqual(json.loads(run.stdout)["case"], "ready")
            self.assertFalse((data / "config.json").exists())
            self.assertEqual(database.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
