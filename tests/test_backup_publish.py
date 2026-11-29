"""БД-7: публикация резерва без жёстких ссылок, резерв на съёмный диск (решение владельца 28.11), фоновый резерв.

Только синтетика во временной папке. Том без жёстких ссылок и съёмный диск подменяются (отказ os.link с кодом
Windows, тип диска): настоящего FAT/exFAT и флешки в CI нет.
"""
import atexit
import os
import shutil
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-backup-publish-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:                       # данные программы — во временную папку до любого импорта
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import core  # noqa: E402
import core_conflicts  # noqa: E402
import dbguard  # noqa: E402
import paths  # noqa: E402
import storage  # noqa: E402
import workflow_page  # noqa: E402

WINDOWS = os.name == "nt"


def no_links_error():
    """Отказ CreateHardLinkW на томе FAT/exFAT: ERROR_INVALID_FUNCTION."""
    if WINDOWS:
        return OSError(0, "Incorrect function", None, 1)
    error = OSError(1, "Operation not permitted")
    return error


class Base(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="pub-", dir=_TMP))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.main = self.base / "state.sqlite3"
        patcher = mock.patch.object(paths, "STATE_DB", self.main)
        patcher.start()
        self.addCleanup(patcher.stop)
        dbguard._forget_all()
        self.addCleanup(dbguard._forget_all)
        self.store = storage.initialize(self.main, initial_display_name="Тест")
        self.addCleanup(self.store.close)

    def leftovers(self, folder):
        return sorted(p.name for p in Path(folder).iterdir() if ".incomplete-" in p.name)

    def assert_backup(self, path):
        copy = storage.open_store_readonly(path)
        try:
            self.assertEqual(copy.db.execute("SELECT locked FROM restore_guard").fetchone()[0], 1)
        finally:
            copy.close()


class PublishTests(Base):
    @unittest.skipUnless(WINDOWS, "переименование без замены — свойство Windows")
    def test_volume_without_hard_links_publishes_by_rename(self):
        target = self.base / "fat" / "copy.sqlite3"
        target.parent.mkdir()
        with mock.patch("storage.os.link", side_effect=no_links_error()) as link:
            report = self.store.backup(target)
        link.assert_called_once()
        self.assertEqual(report["integrity"], "ok")
        self.assert_backup(target)
        self.assertEqual(self.leftovers(target.parent), [])

    @unittest.skipUnless(WINDOWS, "переименование без замены — свойство Windows")
    def test_rename_never_replaces_existing_file(self):
        staged = self.base / "staged.bin"
        staged.write_bytes(b"new")
        destination = self.base / "existing.bin"
        destination.write_bytes(b"old")
        with mock.patch("storage.os.link", side_effect=no_links_error()), self.assertRaises(FileExistsError):
            storage._publish_new(staged, destination)
        self.assertEqual(destination.read_bytes(), b"old")
        self.assertEqual(staged.read_bytes(), b"new")

    @unittest.skipIf(WINDOWS, "вне Windows rename заменяет молча — там отказ")
    def test_posix_volume_without_links_is_refused(self):
        staged = self.base / "staged.bin"
        staged.write_bytes(b"new")
        with mock.patch("storage.os.link", side_effect=no_links_error()), self.assertRaises(OSError):
            storage._publish_new(staged, self.base / "copy.bin")
        self.assertFalse((self.base / "copy.bin").exists())

    def test_other_link_errors_are_not_hidden(self):
        target = self.base / "copy.sqlite3"
        with mock.patch("storage.os.link", side_effect=OSError("injected")), self.assertRaises(OSError):
            self.store.backup(target)
        self.assertFalse(target.exists())
        self.assertEqual(self.leftovers(self.base), [])


class InitializeLeftoverTests(unittest.TestCase):
    """Б29-1: база создана и проверена, а временное имя не удалилось (его держит другая программа)."""

    def test_initialize_returns_store_and_leaves_one_second_name(self):
        self.run_initialize(sys_stderr=None)

    def test_broken_stderr_does_not_fail_published_database(self):
        """T279-1: закрытый или неисправный stderr — не отказ уже созданной базы."""
        class BrokenStderr:
            def write(self, text):
                raise OSError("stderr closed")

            def flush(self):
                raise ValueError("I/O operation on closed file")
        self.run_initialize(sys_stderr=BrokenStderr())

    def run_initialize(self, sys_stderr):
        base = Path(tempfile.mkdtemp(prefix="init-left-", dir=_TMP))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        db = base / "state.sqlite3"
        patcher = mock.patch.object(paths, "STATE_DB", db)
        patcher.start()
        self.addCleanup(patcher.stop)
        linked = {"done": False}
        real_link, real_unlink = os.link, Path.unlink

        def link(src, dst, *args, **kwargs):
            real_link(src, dst, *args, **kwargs)
            linked["done"] = True

        def unlink(path, *args, **kwargs):
            if linked["done"] and ".incomplete-" in path.name and not path.name.endswith(("-wal", "-shm")):
                raise PermissionError(32, "held by another program")
            return real_unlink(path, *args, **kwargs)
        err = sys_stderr if sys_stderr is not None else mock.MagicMock()
        with mock.patch.object(storage.os, "link", side_effect=link),                 mock.patch.object(Path, "unlink", autospec=True, side_effect=unlink),                 mock.patch.object(sys, "stderr", err):
            store = storage.initialize(db, initial_display_name="Тест")
        self.addCleanup(store.close)
        self.assertIsNotNone(store.db.execute("SELECT count(*) FROM sqlite_master").fetchone())
        if sys_stderr is None:
            self.assertIn("временное имя не удалилось", "".join(c.args[0] for c in err.write.call_args_list))
        second = [p for p in base.iterdir() if ".incomplete-" in p.name]
        self.assertEqual(len(second), 1)
        self.assertTrue(os.path.samefile(second[0], db))
        self.assertEqual(storage.validate_copy(db, live=True)["integrity"], "ok")
        report = core.leftovers_report()
        self.assertEqual([item["path"] for item in report["items"]], [str(second[0])])


class PublishedLeftoverTests(Base):
    """T264-4: резерв опубликован, а временное имя не удалилось (файл держит другая программа)."""

    def unlink_fails_after_publish(self):
        published = {"done": False}
        real_publish, real_unlink = storage._publish_new, Path.unlink

        def publish(staged, destination):
            result = real_publish(staged, destination)
            published["done"] = True
            return result

        def unlink(path, *args, **kwargs):
            if published["done"] and ".incomplete-" in path.name and not path.name.endswith(("-wal", "-shm")):
                raise PermissionError(32, "held by another program")
            return real_unlink(path, *args, **kwargs)
        return mock.patch.object(storage, "_publish_new", side_effect=publish),             mock.patch.object(Path, "unlink", autospec=True, side_effect=unlink)

    def check(self, destination):
        p1, p2 = self.unlink_fails_after_publish()
        with p1, p2:
            result = core_conflicts.backup_store(destination)
        self.assertTrue(destination.is_file())
        self.assertTrue(result["report"]["staging_left"])
        self.assertTrue(any("Резерв создан" in line for line in result["warning"]))
        self.assertFalse(any(str(self.base) in line for line in result["warning"]), "без путей")
        return result

    def test_published_backup_is_not_reported_as_error(self):
        destination = self.base / "backup.sqlite3"
        self.check(destination)
        self.assert_backup(destination)
        self.assertEqual(len(self.leftovers(self.base)), 1, "временный файл остался и виден как остаток")

    def test_published_backup_on_removable_drive_is_not_reported_as_error(self):
        stick = self.base / "stick"
        stick.mkdir()
        mark = os.path.normcase(str(stick.resolve()))
        with mock.patch.object(storage, "_drive_type", side_effect=lambda p: 2 if os.path.normcase(
                str(Path(p).resolve())).startswith(mark) else 3):
            result = self.check(stick / "copy.sqlite3")
        self.assertEqual(len(result["report"]["staging_left"]), 2, "на носителе и рядом с базой")


class SecondNameTests(Base):
    def test_second_name_of_the_working_base_is_refused_without_opening(self):
        """T264-6, T267-1: просмотр «резерва», который на деле второе имя рабочей базы, — отказ, файл не открывается
        (решение Архитектора при слиянии №264 и №275: отказ, а не чтение под основным именем)."""
        alias = self.base / "alias.sqlite3"
        try:
            os.link(self.main, alias)
        except OSError:
            self.skipTest("том без жёстких ссылок")
        self.store.db.execute("PRAGMA wal_autocheckpoint=0")
        stamp = "2030-03-04T07:00:00+00:00"
        self.store.db.execute("INSERT INTO local_users VALUES ('00000000-0000-4000-8000-000000000099', 'в журнале', "
                              "?, ?)", (stamp, stamp))
        self.assertGreater(os.path.getsize(str(self.main) + "-wal"), 0)
        with mock.patch.object(storage, "_connect", side_effect=AssertionError("файл открыт SQLite")):
            with self.assertRaisesRegex(core.CoreError, "второе имя рабочей базы"):
                core_conflicts.inspect_backup(alias)
        self.assertFalse(Path(str(alias) + "-wal").exists(), "у второго имени служебных файлов не появилось")
        self.assertFalse(Path(str(alias) + "-shm").exists(), "у второго имени служебных файлов не появилось")
        # под основным именем рабочая база читается живым чтением: видно записанное в -wal
        info = core_conflicts.inspect_backup(self.main)
        self.assertIn("в журнале", [user["display_name"] for user in info["users"]])


class RemovableTests(Base):
    def setUp(self):
        super().setUp()
        self.stick = self.base / "stick"
        self.stick.mkdir()
        stick = os.path.normcase(str(self.stick.resolve()))
        self.drive = mock.patch.object(
            storage, "_drive_type",
            side_effect=lambda p: 2 if os.path.normcase(str(Path(p).resolve())).startswith(stick) else 3)
        self.drive.start()
        self.addCleanup(self.drive.stop)

    @unittest.skipUnless(WINDOWS, "тип диска проверяется только в Windows")
    def test_data_folder_on_removable_drive_is_still_refused(self):
        """Съёмный диск разрешён только назначению резерва; база, папка данных, корни — как прежде."""
        with self.assertRaises(ValueError):
            storage.check_local_path(self.stick / "state.sqlite3")
        storage.check_local_path(self.stick / "copy.sqlite3", allow_removable=True)

    @unittest.skipUnless(WINDOWS, "тип диска проверяется только в Windows")
    def test_backup_on_removable_drive_can_be_inspected_for_restore(self):
        """T264-1: резерв, который программа положила на съёмный диск, читается мастером восстановления."""
        core_conflicts.backup_store(self.stick / "copy.sqlite3")
        with self.assertRaises(ValueError):
            storage.open_snapshot_readonly(self.stick / "copy.sqlite3")   # общий читатель — по-прежнему не съёмный
        info = core_conflicts.inspect_backup(self.stick / "copy.sqlite3")
        self.assertTrue(info["restore_guard_locked"])
        self.assertEqual(sorted(p.name for p in self.stick.iterdir()), ["copy.sqlite3"], "на носителе без следов")

    def test_foreign_file_with_the_temporary_name_is_not_deleted(self):
        """T264-6: имя временного файла на носителе занято (совпадение) — отказ, чужой файл цел."""
        token = uuid.UUID(int=7)
        foreign = self.stick / ("copy.sqlite3.incomplete-" + token.hex)
        foreign.write_bytes(b"not ours")
        with mock.patch.object(storage.uuid, "uuid4", return_value=token), self.assertRaises(FileExistsError):
            core_conflicts.backup_store(self.stick / "copy.sqlite3")
        self.assertEqual(foreign.read_bytes(), b"not ours")
        self.assertFalse((self.stick / "copy.sqlite3").exists())

    def test_removable_destination_copies_through_local_folder(self):
        stages = []
        result = core_conflicts.backup_store(self.stick / "copy.sqlite3", on_stage=stages.append)
        self.assertEqual(result["report"]["integrity"], "ok")
        local = self.base / "check.sqlite3"                    # программа не открывает базы на съёмном носителе
        shutil.copyfile(self.stick / "copy.sqlite3", local)
        self.assert_backup(local)
        self.assertEqual(stages, ["copy", "verify", "transfer", "publish"])
        self.assertEqual(self.leftovers(self.stick), [])
        self.assertEqual(self.leftovers(self.base), [])

    def test_changed_bytes_on_the_drive_leave_nothing(self):
        with mock.patch.object(storage, "_file_sha256", side_effect=["a" * 64, "b" * 64]), \
                self.assertRaises(storage.StorageError):
            self.store.backup(self.stick / "copy.sqlite3")
        self.assertEqual(list(self.stick.iterdir()), [])
        self.assertEqual(self.leftovers(self.base), [])


class ScreenTaskTests(unittest.TestCase):
    def test_background_backup_reports_stages_and_result(self):
        release = threading.Event()
        seen = []

        def fake(destination, on_stage=None):
            on_stage("copy")
            seen.append(destination)
            release.wait(10)
            on_stage("verify")
            return {"destination": destination, "report": {"integrity": "ok", "schema_version": 4}}

        tasks = workflow_page.BackupTasks()
        with mock.patch.object(core, "backup_store", side_effect=fake):
            started = tasks.start("C:/b.sqlite3")
            self.assertEqual(started["state"], "running")
            with self.assertRaises(core.CoreError):
                tasks.start("C:/c.sqlite3")                      # один резерв за раз
            release.set()
            done = tasks.wait(started["task_id"])
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["result"]["report"]["integrity"], "ok")
        self.assertEqual(seen, ["C:/b.sqlite3"])

    def test_background_failure_is_explained(self):
        tasks = workflow_page.BackupTasks()
        with mock.patch.object(core, "backup_store", side_effect=ValueError("network paths are not supported")):
            failed = tasks.wait(tasks.start("E:/b.sqlite3")["task_id"])
        self.assertEqual(failed["state"], "failed")
        self.assertIn("network paths are not supported", failed["error"])
        with self.assertRaises(core.CoreError):
            tasks.status("нет-такого")
        with mock.patch.object(core, "backup_store", side_effect=storage.Busy("database is busy")):
            busy = tasks.wait(tasks.start("C:/b.sqlite3")["task_id"])
        self.assertIn("занята", busy["error"])


if __name__ == "__main__":
    unittest.main()
