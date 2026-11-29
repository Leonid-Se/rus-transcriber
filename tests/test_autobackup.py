"""БД-4(б): автоматический резерв раз в рабочий день, прореживание И-1а, замена копии дня, защита от испорченных.

Эталон прореживания — таблицы 2.1 (N = 9) и 2.2 (N = 8) из ops `research/2026-11-28-sqlite-audit/opus-plan-2-answers.md`
(вывод `thinning_sim_3.py`). Только синтетика во временной папке; часы и пояс подменяются, время записей
задаётся строками базы.
"""
import atexit
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-autobackup-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:                       # данные программы — во временную папку до любого импорта
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import autobackup  # noqa: E402
import dbguard  # noqa: E402
import paths  # noqa: E402
import selfcheck  # noqa: E402
import storage  # noqa: E402

TZ = timezone(timedelta(hours=3))                    # пояс компьютера в тестах: Москва
TABLE_N9 = {9: "1 2 3 4 5 6 7 8 9", 10: "1 3 4 5 6 7 8 9 10", 11: "1 3 5 6 7 8 9 10 11",
            12: "1 3 5 7 8 9 10 11 12", 13: "1 3 5 7 9 10 11 12 13", 14: "1 3 5 7 9 11 12 13 14",
            15: "1 3 5 7 9 11 13 14 15", 16: "1 3 5 7 9 11 14 15 16", 17: "1 3 5 7 9 11 15 16 17",
            18: "1 3 5 7 9 11 16 17 18", 19: "1 3 5 7 9 11 17 18 19"}
TABLE_N8 = {8: "1 2 3 4 5 6 7 8", 9: "1 3 4 5 6 7 8 9", 10: "1 3 5 6 7 8 9 10", 11: "1 3 5 7 8 9 10 11",
            12: "1 3 5 7 9 10 11 12", 13: "1 3 5 7 9 11 12 13", 14: "1 3 5 7 9 12 13 14", 15: "1 3 5 7 9 13 14 15"}


def local(day, hour, minute=0, second=0):
    """Местное время TZ -> datetime с поясом."""
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=TZ)


class FailureStatusLockTests(unittest.TestCase):
    def test_failure_leaves_mirror_status_intact_while_another_operation_holds_lock(self):
        import automirror

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            failure, mirror = autobackup.Folder(path), autobackup.Folder(path)
            mirror.prepare()
            self.assertTrue(mirror.try_lock())
            try:
                automirror._save(mirror, {"last_success": "synthetic"})
                with mock.patch.object(failure, "load_status", wraps=failure.load_status) as read:
                    failure.record_failure("unverified")
                    read.assert_not_called()
                self.assertEqual(mirror.load_status(), {"mirror": {"last_success": "synthetic"}})
            finally:
                mirror.unlock()
            failure.record_failure("unverified")
            status = mirror.load_status()
            self.assertEqual(status["mirror"], {"last_success": "synthetic"})
            self.assertEqual(status["last_failure"]["kind"], "unverified")
            self.assertTrue(mirror.try_lock())
            mirror.unlock()

    def test_recording_failure_does_not_release_callers_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            folder, other = autobackup.Folder(path), autobackup.Folder(path)
            folder.prepare()
            self.assertTrue(folder.try_lock())
            try:
                folder.record_failure("suspect")
                self.assertEqual(folder.load_status()["last_failure"]["kind"], "suspect")
                acquired = other.try_lock()
                other.unlock()
                self.assertFalse(acquired)
            finally:
                folder.unlock()


class SnapshotTimeoutTests(unittest.TestCase):
    def test_locked_source_times_out_and_removes_only_staged_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.sqlite3"
            staged = Path(tmp) / "staged.sqlite3"
            with closing(sqlite3.connect(source)) as writer, closing(sqlite3.connect(source, timeout=0.05)) as reader:
                writer.execute("CREATE TABLE sample (value INTEGER)")
                writer.execute("INSERT INTO sample VALUES (17)")
                writer.commit()
                reader.row_factory = sqlite3.Row
                store = storage.Store(reader)
                writer.execute("BEGIN EXCLUSIVE")
                try:
                    with self.assertRaisesRegex(storage.Conflict, "deadline exceeded"):
                        store.snapshot_into(staged, timeout=0.1)
                    self.assertFalse(staged.exists())
                finally:
                    writer.rollback()
                store.snapshot_into(staged, timeout=2)
                with closing(sqlite3.connect(staged)) as snapshot:
                    self.assertEqual(snapshot.execute("SELECT value FROM sample").fetchone(), (17,))


class WorkdayTests(unittest.TestCase):
    def test_boundary_at_four(self):
        day = date(2030, 3, 5)
        self.assertEqual(autobackup.workday(local(day, 3, 59, 59), TZ), "2030-03-04")
        self.assertEqual(autobackup.workday(local(day, 4, 0, 0), TZ), "2030-03-05")
        self.assertEqual(autobackup.workday(local(day, 0, 40), TZ), "2030-03-04")
        self.assertEqual(autobackup.workday(local(day, 23, 59), TZ), "2030-03-05")

    def test_time_zone_of_the_computer_counts(self):
        moment = datetime(2030, 3, 5, 1, 30, tzinfo=timezone.utc)          # 04:30 в Москве, 20:30 накануне в Нью-Йорке
        self.assertEqual(autobackup.workday(moment, TZ), "2030-03-05")
        self.assertEqual(autobackup.workday(moment, timezone(timedelta(hours=-5))), "2030-03-04")
        self.assertEqual(autobackup.workday("2030-03-05T01:30:00+00:00", TZ), "2030-03-05")
        self.assertEqual(autobackup.workday("2030-03-05T01:30:00", TZ), "2030-03-05", "время без пояса — UTC")


class FakeCopies:
    """Опись и файлы копий одинакового размера: прореживание без базы."""

    def __init__(self, case, size=1000):
        self.base = Path(tempfile.mkdtemp(prefix="rot-", dir=_TMP))
        case.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.folder = autobackup.Folder(self.base / "state.sqlite3")
        self.folder.prepare()
        self.manifest = self.folder.load_manifest()
        self.size = size
        self.questions = []

    def step(self, number, limit):
        day = (date(2030, 1, 1) + timedelta(days=number)).isoformat()
        name = f"state-{day}.sqlite3"
        body = (f"копия {number} ".encode() * self.size)[:self.size]
        (self.folder.path / name).write_bytes(body)
        self.manifest["copies"].append({"name": name, "workday": day, "size": self.size, "step": number,
                                        "last_write": f"{day}T12:00:00+00:00",
                                        "sha256": autobackup._sha256(self.folder.path / name)})
        self.folder.save_manifest(self.manifest)
        self.questions.append(autobackup.rotate(self.folder, self.manifest, limit))
        return [entry["step"] for entry in self.manifest["copies"]]


class RotationTests(unittest.TestCase):
    def run_table(self, n, table, steps):
        copies = FakeCopies(self)
        for number in range(1, steps + 1):
            kept = copies.step(number, n * copies.size)
            if number in table:
                self.assertEqual(" ".join(map(str, kept)), table[number], f"N={n}, шаг {number}")
        files = sorted(p.name for p in copies.folder.path.glob("state-*.sqlite3"))
        self.assertEqual(files, sorted(entry["name"] for entry in copies.manifest["copies"]), "файлы = опись")
        return copies

    def test_reference_table_n9(self):
        copies = self.run_table(9, TABLE_N9, 19)
        self.assertEqual([q for q in copies.questions[:15] if q], [], "до шага 2N − 2 вопроса нет")
        self.assertEqual(copies.questions[15], {"kind": "limit"}, "вопрос — с шага 16")

    def test_reference_table_n8(self):
        copies = self.run_table(8, TABLE_N8, 15)
        self.assertIsNone(copies.questions[12])
        self.assertEqual(copies.questions[13], {"kind": "limit"}, "вопрос — с шага 14")

    def test_oldest_and_three_newest_always_kept(self):
        for n in range(4, 11):
            copies = FakeCopies(self)
            for number in range(1, 6 * n + 1):
                kept = copies.step(number, n * copies.size)
                self.assertEqual(kept[0], 1, (n, number))
                self.assertLessEqual(len(kept), n, (n, number))
                if number >= 3:
                    self.assertEqual(kept[-3:], list(range(number - 2, number + 1)), (n, number))

    def test_count_limit_ten(self):
        copies = FakeCopies(self)
        for number in range(1, 30):
            kept = copies.step(number, 10 ** 12)
        self.assertEqual(len(kept), 10)
        self.assertEqual(kept[0], 1)

    def test_small_limit_keeps_four_protected_and_asks(self):
        """Ответ владельца на В-1: самая старая и три свежие хранятся сверх предела, человеку — сразу вопрос."""
        copies = FakeCopies(self)
        for number in range(1, 8):
            kept = copies.step(number, 3 * copies.size)
        self.assertEqual(kept, [1, 5, 6, 7])
        self.assertEqual(copies.questions[-1], {"kind": "small_limit"})

    def test_limit_lowered_mid_pass(self):
        copies = FakeCopies(self)
        for number in range(1, 12):
            kept = copies.step(number, 9 * copies.size)
        kept = copies.step(12, 6 * copies.size)                       # база выросла: помещается меньше копий
        self.assertLessEqual(len(kept), 6)
        self.assertEqual((kept[0], kept[-3:]), (1, [10, 11, 12]))

    def test_delete_refuses_foreign_names_links_and_changed_files(self):
        copies = FakeCopies(self)
        copies.step(1, 10 ** 9)
        entry = copies.manifest["copies"][0]
        with self.assertRaises(autobackup.ManifestError):
            copies.folder.delete_copy("notes.txt", 1, "0" * 64)
        with self.assertRaises(autobackup.ManifestError):
            copies.folder.delete_copy(entry["name"], entry["size"], "0" * 64)
        self.assertTrue((copies.folder.path / entry["name"]).exists())
        # T266-18: ссылка под именем копии — отказ, сам файл и цель ссылки целы
        target = copies.base / "outside.sqlite3"
        target.write_bytes(b"x" * entry["size"])
        link = copies.folder.path / "state-2031-01-01.sqlite3"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            link = None                                    # Windows без права на ссылки: проверка отметки ниже
        if link is not None:
            with self.assertRaises(autobackup.ManifestError):
                copies.folder.delete_copy(link.name, entry["size"], autobackup._sha256(target))
            self.assertTrue(link.is_symlink() and target.exists())
        with mock.patch.object(autobackup, "_is_link", side_effect=lambda p: Path(p).name == entry["name"]), \
                self.assertRaises(autobackup.ManifestError):
            copies.folder.delete_copy(entry["name"], entry["size"], entry["sha256"])     # reparse point — отказ
        self.assertTrue((copies.folder.path / entry["name"]).exists())

    def test_changed_copy_is_set_aside_before_any_deletion(self):
        """T266-2: защищённая копия испорчена без смены размера — до удаления исправной она отложена, ничего не
        удалено; следующее прореживание идёт по исправным."""
        copies = FakeCopies(self)
        for number in range(1, 10):
            copies.step(number, 9 * copies.size)
        oldest = copies.folder.path / copies.manifest["copies"][0]["name"]
        body = bytearray(oldest.read_bytes())
        body[100:110] = b"\x00" * 10
        oldest.write_bytes(bytes(body))
        with self.assertRaises(autobackup.Failure) as failed:
            copies.step(10, 9 * copies.size)
        self.assertEqual(failed.exception.kind, "changed")
        self.assertEqual([e["step"] for e in copies.manifest["copies"]], list(range(2, 11)), "ничего не удалено")
        self.assertEqual(len(copies.manifest["suspect"]), 1)
        self.assertEqual(copies.manifest["suspect"][0]["reason"], "changed")
        self.assertTrue((copies.folder.suspect_path / copies.manifest["suspect"][0]["name"]).is_file())
        copies.step(11, 9 * copies.size)
        self.assertEqual(len(copies.manifest["copies"]), 9)
        self.assertEqual(copies.manifest["copies"][0]["step"], 2)

    def test_crash_between_setting_aside_and_manifest_is_resolved(self):
        """T266b-4: сбой после переноса изменившейся копии в suspect, до записи описи — следующий запуск не
        останавливается на описи: копия учтена как отложенная, файл на месте, прореживание идёт дальше."""
        copies = FakeCopies(self)
        for number in range(1, 10):
            copies.step(number, 9 * copies.size)
        oldest = copies.folder.path / copies.manifest["copies"][0]["name"]
        body = bytearray(oldest.read_bytes())
        body[100:110] = b"\x00" * 10
        oldest.write_bytes(bytes(body))

        class Crash(BaseException):
            pass
        real = os.rename

        def rename_then_crash(source, target):
            real(source, target)
            if Path(target).parent.name == "suspect":
                raise Crash
        with mock.patch("os.rename", rename_then_crash), self.assertRaises(Crash):
            copies.step(10, 9 * copies.size)
        manifest = copies.folder.load_manifest()                        # опись с диска, как при новом запуске
        with self.assertRaises(autobackup.Failure) as failed:          # T266c-4: порча не теряется
            autobackup.recover(copies.folder, manifest)
        self.assertEqual(failed.exception.kind, "changed")
        manifest = copies.folder.load_manifest()
        autobackup.recover(copies.folder, manifest)                     # опись доведена: дальше как обычно
        self.assertEqual([e["step"] for e in manifest["copies"]], list(range(2, 11)), "ничего не удалено")
        self.assertEqual([e["reason"] for e in manifest["suspect"]], ["changed"])
        aside = copies.folder.suspect_path / manifest["suspect"][0]["name"]
        self.assertEqual(autobackup._sha256(aside), manifest["suspect"][0]["sha256"])
        self.assertFalse(any("setting_aside" in e for e in manifest["copies"]))
        copies.manifest = manifest
        copies.step(11, 9 * copies.size)
        self.assertEqual(len(copies.manifest["copies"]), 9)

    def test_crash_before_setting_aside_keeps_the_copy_listed(self):
        """T266b-4: сбой до переноса — копия на месте и в описи, следующий запуск переносит её заново."""
        copies = FakeCopies(self)
        for number in range(1, 10):
            copies.step(number, 9 * copies.size)
        oldest = copies.folder.path / copies.manifest["copies"][0]["name"]
        body = bytearray(oldest.read_bytes())
        body[100:110] = b"\x00" * 10
        oldest.write_bytes(bytes(body))

        class Crash(BaseException):
            pass
        with mock.patch("os.rename", side_effect=Crash), self.assertRaises(Crash):
            copies.step(10, 9 * copies.size)
        manifest = copies.folder.load_manifest()
        autobackup.recover(copies.folder, manifest)
        self.assertEqual(len(manifest["copies"]), 10)
        self.assertTrue(oldest.is_file())
        self.assertFalse(any("setting_aside" in e for e in manifest["copies"]))

    def test_copy_of_other_size_is_set_aside_not_a_manifest_failure(self):
        """T269c-4 (общий recover): копия описи изменила размер — она откладывается как изменившаяся, опись не
        объявляется сломанной; пропавшая копия — по-прежнему ошибка описи."""
        copies = FakeCopies(self)
        for number in range(1, 4):
            copies.step(number, 9 * copies.size)
        first = copies.folder.path / copies.manifest["copies"][0]["name"]
        first.write_bytes(first.read_bytes() + b"tail")
        manifest = copies.folder.load_manifest()
        with self.assertRaises(autobackup.Failure) as failed:
            autobackup.recover(copies.folder, manifest)
        self.assertEqual(failed.exception.kind, "changed")
        manifest = copies.folder.load_manifest()
        self.assertEqual([e["step"] for e in manifest["copies"]], [2, 3])
        self.assertEqual([e["reason"] for e in manifest["suspect"]], ["changed"])
        (copies.folder.path / manifest["copies"][0]["name"]).unlink()
        with self.assertRaises(autobackup.ManifestError):
            autobackup.recover(copies.folder, copies.folder.load_manifest())

    def test_crash_between_deletion_and_manifest_is_completed(self):
        """T266-1: сбой после удаления вытесняемой, до записи описи — следующий запуск доводит, резервы идут."""
        copies = FakeCopies(self)
        for number in range(1, 10):
            copies.step(number, 9 * copies.size)

        class Crash(BaseException):
            pass
        real = autobackup.Folder.delete_copy

        def delete_then_crash(folder, *args):
            real(folder, *args)
            raise Crash
        with mock.patch.object(autobackup.Folder, "delete_copy", delete_then_crash), self.assertRaises(Crash):
            copies.step(10, 9 * copies.size)
        manifest = copies.folder.load_manifest()                        # опись с диска, как при новом запуске
        autobackup.recover(copies.folder, manifest)
        self.assertEqual([e["step"] for e in manifest["copies"]], [1, 3, 4, 5, 6, 7, 8, 9, 10])
        self.assertFalse(any("deleting" in e for e in manifest["copies"]))

    def test_crash_before_deletion_keeps_the_copy_and_the_pass(self):
        copies = FakeCopies(self)
        for number in range(1, 10):
            copies.step(number, 9 * copies.size)
        pointer = copies.manifest["thin_pointer"]

        class Crash(BaseException):
            pass
        with mock.patch.object(autobackup.Folder, "delete_copy", side_effect=Crash), self.assertRaises(Crash):
            copies.step(10, 9 * copies.size)
        manifest = copies.folder.load_manifest()
        autobackup.recover(copies.folder, manifest)
        self.assertEqual(len(manifest["copies"]), 10, "копия на месте")
        self.assertEqual(manifest["thin_pointer"], pointer, "проход — как до удаления")
        self.assertFalse(any("deleting" in e for e in manifest["copies"]))

    def test_last_copy_without_damaged_edits_is_protected(self):
        """T266-13: в базе появились повреждённые правки — последняя копия без них не вытесняется."""
        copies = [{"name": f"c{i}"} for i in range(8)]
        for entry in copies[4:]:
            entry["damaged_copies"] = 1
        self.assertIn(3, autobackup._protected(copies))
        self.assertEqual(autobackup._protected([{"name": f"c{i}"} for i in range(8)]), {0, 5, 6, 7})


class DailyTests(unittest.TestCase):
    """Шаг при запуске на настоящей синтетической базе (backup API, validate_copy)."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="daily-", dir=_TMP))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.main = self.base / "state.sqlite3"
        patcher = mock.patch.object(paths, "STATE_DB", self.main)
        patcher.start()
        self.addCleanup(patcher.stop)
        dbguard._forget_all()
        self.addCleanup(dbguard._forget_all)
        storage.initialize(self.main, initial_display_name="Тест").close()
        self.folder = autobackup.Folder(self.main)
        self.config = {"db_backup_auto": True, "db_backup_max_gb": 1.0}
        self.users = 0

    def write(self, moment):
        """Запись в базу с заданным временем (строка пользователя: свой столбец времени)."""
        self.users += 1
        store = storage.open_store(self.main)
        try:
            stamp = moment.astimezone(timezone.utc).isoformat()
            store.db.execute("INSERT INTO local_users VALUES (?, ?, ?, ?)",
                             (f"00000000-0000-4000-8000-{self.users:012d}", f"u{self.users}", stamp, stamp))
        finally:
            store.close()

    def launch(self, moment, **extra):
        return autobackup.start_daily(now=moment, tz=TZ, background=False, config={**self.config, **extra})

    def manifest(self):
        return json.loads(self.folder.manifest_path.read_text(encoding="utf-8"))

    def names(self):
        return [entry["name"] for entry in self.manifest()["copies"]]

    def files(self):
        return sorted(p.name for p in self.folder.path.iterdir() if p.is_file())

    def test_first_launch_of_workday_dates_copy_by_last_write(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 20, 0))
        self.write(local(monday + timedelta(days=1), 0, 40))          # ночь вторника — ещё понедельник
        result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(result["state"], "added")
        self.assertEqual(self.names(), ["state-2030-03-04.sqlite3"])
        copy = self.folder.path / "state-2030-03-04.sqlite3"
        opened = storage.open_store_readonly(copy)
        try:
            self.assertEqual(opened.db.execute("SELECT locked FROM restore_guard").fetchone()[0], 1)
        finally:
            opened.close()
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 15, 0))["state"], "done_today")
        self.assertFalse([p for p in self.folder.path.iterdir() if ".incomplete-" in p.name])

    def test_launch_at_two_after_copy_of_the_same_workday(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.assertEqual(self.launch(local(monday, 12, 0))["state"], "added")
        self.write(local(monday, 23, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 2, 0))["state"], "done_today",
                         "02:00 вторника — ещё рабочий день понедельника: копия посреди ночного сеанса не снимается")

    def test_unchanged_base_is_skipped(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 9, 0))["state"], "unchanged")
        self.assertEqual(len(self.names()), 1)

    def test_same_workday_later_write_replaces_copy(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        first = self.manifest()["copies"][0]["sha256"]
        self.write(local(monday + timedelta(days=1), 3, 59))         # 03:59 — ещё понедельник
        result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(result["state"], "replaced")
        copies = self.manifest()["copies"]
        self.assertEqual([c["name"] for c in copies], ["state-2030-03-04.sqlite3"])
        self.assertNotEqual(copies[0]["sha256"], first)
        self.assertEqual(self.files(), [".lock", "manifest.json", "state-2030-03-04.sqlite3", "status.json"])
        self.write(local(monday + timedelta(days=1), 4, 0))          # 04:00 — уже вторник
        self.assertEqual(self.launch(local(monday + timedelta(days=2), 9, 0))["state"], "added")
        self.assertEqual(self.names(), ["state-2030-03-04.sqlite3", "state-2030-03-05.sqlite3"])

    def test_crash_between_rename_and_publish_keeps_previous_copy(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        previous = self.manifest()["copies"][0]
        self.write(local(monday, 18, 0))

        class Crash(BaseException):
            pass
        with mock.patch.object(storage, "_publish_new", side_effect=Crash), self.assertRaises(Crash):
            self.launch(local(monday + timedelta(days=1), 9, 0))
        asides = [p for p in self.folder.path.iterdir() if ".replaced-" in p.name]
        self.assertEqual(len(asides), 1, "прежняя копия цела под вторым именем")
        self.assertEqual(autobackup._sha256(asides[0]), previous["sha256"])
        self.assertIn("replacing", self.manifest()["copies"][0], "в описи она действующая")
        result = self.launch(local(monday + timedelta(days=1), 10, 0))  # следующий запуск: возврат на место и шаг
        self.assertEqual(result["state"], "replaced")
        self.assertFalse([p for p in self.folder.path.iterdir() if ".replaced-" in p.name])
        self.assertEqual(self.names(), ["state-2030-03-04.sqlite3"])
        self.assertNotIn("replacing", self.manifest()["copies"][0])

    def test_crash_after_publish_is_completed_by_next_launch(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.write(local(monday, 18, 0))
        real = self.folder.save_manifest
        calls = []

        class Crash(BaseException):
            pass

        def save(manifest):
            calls.append(1)
            if len(calls) == 2:                                       # 1 — «заменяется», 2 — после публикации
                raise Crash
            real(manifest)
        with mock.patch.object(autobackup.Folder, "save_manifest", side_effect=lambda m: save(m)), \
                self.assertRaises(Crash):
            self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 10, 0))["state"], "unchanged",
                         "опубликованная копия доведена по описи; новых записей нет")
        copies = self.manifest()["copies"]
        self.assertEqual(len(copies), 1)
        self.assertEqual(autobackup._sha256(self.folder.path / copies[0]["name"]), copies[0]["sha256"])
        self.assertFalse([p for p in self.folder.path.iterdir() if ".replaced-" in p.name])

    def counted_users(self):
        """В сводку считаются и пользователи: у синтетической базы тестов строки только в local_users."""
        return mock.patch.object(autobackup, "COUNT_TABLES", autobackup.COUNT_TABLES + ("local_users",))

    def sql(self, *statements):
        store = storage.open_store(self.main)
        try:
            for statement, args in statements:
                store.db.execute(statement, args)
        finally:
            store.close()

    def test_equal_time_with_fewer_rows_is_checked(self):
        """T266-10: время последней записи то же, а строк меньше — не «без изменений», а подозрительная копия."""
        monday = date(2030, 3, 4)
        with self.counted_users():
            self.write(local(monday, 10, 0))
            self.write(local(monday, 11, 0))
            self.assertEqual(self.launch(local(monday, 12, 0))["state"], "added")
            self.sql(("DELETE FROM local_users WHERE display_name='u1'", ()))
            before = self.names()
            result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(result["state"], "suspect")
        self.assertEqual(self.names(), before)

    def test_new_installation_alone_does_not_skip_the_check(self):
        """T266-9: новая установка в той же базе (тот же файл) — сверка как обычно."""
        monday = date(2030, 3, 4)
        with self.counted_users():
            self.write(local(monday, 10, 0))
            self.write(local(monday, 11, 0))
            self.launch(local(monday, 12, 0))
            store = storage.open_store_readonly(self.main)
            try:
                user = store.db.execute("SELECT current_user_id FROM installations").fetchone()[0]
            finally:
                store.close()
            self.sql(("DELETE FROM local_users WHERE display_name IN ('u1', 'u2')", ()),
                     ("INSERT INTO installations VALUES (?, ?, 1)", ("10000000-0000-4000-8000-000000000001", user)))
            self.write(local(monday, 13, 0))      # время позже прежнего: решает только сверка числа строк
            result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(result["state"], "suspect")

    def restore(self, source, installation="10000000-0000-4000-8000-000000000002"):
        """Восстановление, как rebind_restored_copy: копия под именем базы, замок снят, новая активная установка."""
        restored = self.base / "restored.sqlite3"
        shutil.copyfile(source, restored)
        store = storage.open_store(restored)
        try:
            user = store.db.execute("SELECT current_user_id FROM installations").fetchone()[0]
            store.db.execute("UPDATE installations SET active=0")
            store.db.execute("INSERT INTO installations VALUES (?, ?, 1)", (installation, user))
            store.db.execute("UPDATE restore_guard SET locked=0 WHERE id=1")
        finally:
            store.close()
        os.replace(restored, self.main)

    def test_restored_base_is_not_suspect(self):
        """T266-9: восстановили автоматическую копию (данных меньше, чем в самой свежей) — уменьшение законно."""
        monday = date(2030, 3, 4)
        with self.counted_users():
            self.write(local(monday, 10, 0))
            self.launch(local(monday, 12, 0))
            self.write(local(monday + timedelta(days=1), 10, 0))
            self.launch(local(monday + timedelta(days=1), 12, 0))
            self.restore(self.folder.path / "state-2030-03-04.sqlite3")
            result = self.launch(local(monday + timedelta(days=2), 9, 0))
        self.assertEqual(result["state"], "added")
        self.assertFalse(self.manifest()["suspect"])

    def test_foreign_base_with_lost_rows_is_suspect(self):
        """T266-9: другой файл и новая установка, но данные не совпадают ни с одной копией (строки потеряны) —
        не восстановление: копия подозрительная, ничего не удалено."""
        monday = date(2030, 3, 4)
        with self.counted_users():
            for day in range(3):
                self.write(local(monday + timedelta(days=day), 10, 0))
                self.launch(local(monday + timedelta(days=day), 12, 0))
            before = self.names()
            other = self.base / "other.sqlite3"
            shutil.copyfile(self.main, other)
            store = storage.open_store(other)
            try:
                store.db.execute("DELETE FROM local_users WHERE display_name IN ('u1', 'u2', 'u3')")
            finally:
                store.close()
            self.restore(other, "10000000-0000-4000-8000-000000000009")
            self.write(local(monday + timedelta(days=3), 8, 0))
            result = self.launch(local(monday + timedelta(days=3), 9, 0))
        self.assertEqual(result["state"], "suspect")
        self.assertEqual(self.names(), before)

    def test_foreign_base_stays_suspect_the_next_day(self):
        """T266b-2: подозрительная копия чужой базы не становится доказательством «восстановления» на следующий день."""
        monday = date(2030, 3, 4)
        with self.counted_users():
            for day in range(3):
                self.write(local(monday + timedelta(days=day), 10, 0))
                self.launch(local(monday + timedelta(days=day), 12, 0))
            before = self.names()
            other = self.base / "other.sqlite3"
            shutil.copyfile(self.main, other)
            store = storage.open_store(other)
            try:
                store.db.execute("DELETE FROM local_users WHERE display_name IN ('u1', 'u2', 'u3')")
            finally:
                store.close()
            self.restore(other, "10000000-0000-4000-8000-000000000009")
            self.write(local(monday + timedelta(days=3), 8, 0))
            self.assertEqual(self.launch(local(monday + timedelta(days=3), 9, 0))["state"], "suspect")
            result = self.launch(local(monday + timedelta(days=4), 9, 0))       # база та же, без изменений
        self.assertEqual(result["state"], "suspect")
        self.assertEqual(self.names(), before)
        self.assertEqual(len(self.manifest()["suspect"]), 1, "O-4: та же база второй раз в suspect не копится")
        self.assertEqual(len(list(self.folder.suspect_path.iterdir())), 1)
        self.write(local(monday + timedelta(days=5), 8, 0))                   # база изменилась — новая отложенная
        self.assertEqual(self.launch(local(monday + timedelta(days=5), 9, 0))["state"], "suspect")
        self.assertEqual(len(self.manifest()["suspect"]), 2)

    def test_only_first_and_last_suspect_copies_stay(self):
        """O-4 (решение владельца 29.11.2026, «Первая и последняя»): после чистой копии из подозрительных остаются
        первая и последняя, промежуточные удаляются; чистые копии и файлы вне suspect не трогаются."""
        monday = date(2030, 3, 4)
        with self.counted_users():
            for day in range(3):
                self.write(local(monday + timedelta(days=day), 10, 0))
                self.launch(local(monday + timedelta(days=day), 12, 0))
            before = self.names()
            other = self.base / "other.sqlite3"
            shutil.copyfile(self.main, other)
            store = storage.open_store(other)
            try:
                store.db.execute("DELETE FROM local_users WHERE display_name IN ('u1', 'u2', 'u3')")
            finally:
                store.close()
            self.restore(other, "10000000-0000-4000-8000-000000000009")
            self.write(local(monday + timedelta(days=3), 8, 0))
            for day in range(3, 7):                        # четыре разных подозрительных снимка подряд
                if day > 3:                                # то же число строк, другое содержимое
                    store = storage.open_store(self.main)
                    try:
                        store.db.execute("UPDATE local_users SET display_name=? WHERE display_name LIKE 'u%'",
                                         (f"u-правка-{day}",))
                    finally:
                        store.close()
                known = {entry["name"] for entry in self.manifest()["suspect"]}
                self.assertEqual(self.launch(local(monday + timedelta(days=day), 9, 0))["state"], "suspect")
                if day == 3:
                    first = self.manifest()["suspect"][0]
                if day == 4:
                    third_party = self.folder.suspect_path / "чужой.sqlite3"
                    third_party.write_bytes(b"x")
        suspect = self.manifest()["suspect"]
        self.assertEqual(len(suspect), 2)
        self.assertEqual(suspect[0]["name"], first["name"], "первая после чистой остаётся")
        self.assertNotIn(suspect[1]["name"], known, "последняя (снятая в последний запуск) остаётся")
        on_disk = sorted(p.name for p in self.folder.suspect_path.iterdir())
        self.assertEqual(on_disk, sorted([entry["name"] for entry in suspect] + ["чужой.sqlite3"]))
        self.assertEqual(self.names(), before, "чистые копии не тронуты")
        for entry in suspect:
            self.assertEqual(autobackup._sha256(self.folder.suspect_path / entry["name"]), entry["sha256"])

    def test_crash_while_deleting_middle_suspect_is_resolved(self):
        """O-4: сбой между удалением промежуточной отложенной копии и описью — следующий запуск доводит опись;
        файл на месте — отметка снимается, копия остаётся."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        manifest = self.folder.load_manifest()
        self.folder.suspect_path.mkdir()
        kept = self.folder.suspect_path / "state-2030-03-04-0000000b.sqlite3"
        kept.write_bytes(b"k")
        manifest["suspect"] = [{"name": "state-2030-03-04-0000000a.sqlite3", "deleting": True},
                               {"name": kept.name, "deleting": True}]
        self.folder.save_manifest(manifest)
        autobackup.recover(self.folder, manifest)
        self.assertEqual(self.manifest()["suspect"], [{"name": kept.name}])
        self.assertTrue(kept.exists())

    def test_repeated_loss_keeps_the_copy_between_losses(self):
        """О-db4-1: S1 (первая потеря) → S2…S(k-1) (работа растёт, но меньше чистой) → Sk (вторая потеря, меньше
        S(k-1)). S(k-1) — единственная копия работы между потерями — не удаляется; Sk тоже; человек предупреждён."""
        monday = date(2030, 3, 4)
        with self.counted_users():
            for day in range(3):
                for hour in (8, 9, 10):
                    self.write(local(monday + timedelta(days=day), hour, 0))
                self.launch(local(monday + timedelta(days=day), 12, 0))
            other = self.base / "other.sqlite3"
            shutil.copyfile(self.main, other)
            store = storage.open_store(other)
            try:                                           # первая потеря: шесть строк из девяти
                store.db.execute("DELETE FROM local_users WHERE display_name IN ('u1','u2','u3','u4','u5','u6')")
            finally:
                store.close()
            self.restore(other, "10000000-0000-4000-8000-000000000009")
            names = []
            for day in range(3, 6):                        # S1, S2, S3: работа растёт, но строк меньше, чем в чистой
                self.write(local(monday + timedelta(days=day), 8, 0))
                self.assertEqual(self.launch(local(monday + timedelta(days=day), 9, 0))["state"], "suspect")
                names.append(self.manifest()["suspect"][-1]["name"])
            store = storage.open_store(self.main)
            try:                                           # вторая потеря: работа S2…S3 пропала
                store.db.execute("DELETE FROM local_users WHERE display_name IN ('u11', 'u12')")
            finally:
                store.close()
            self.write(local(monday + timedelta(days=6), 8, 0))
            self.assertEqual(self.launch(local(monday + timedelta(days=6), 9, 0))["state"], "suspect")
            names.append(self.manifest()["suspect"][-1]["name"])
            self.write(local(monday + timedelta(days=7), 8, 0))     # после второй потери работа снова растёт
            self.assertEqual(self.launch(local(monday + timedelta(days=7), 9, 0))["state"], "suspect")
            names.append(self.manifest()["suspect"][-1]["name"])
        kept = [entry["name"] for entry in self.manifest()["suspect"]]
        self.assertNotIn(names[1], kept, "S2 — обычная промежуточная, удалена")
        for name in (names[0], names[2], names[3], names[4]):  # S1 первая, S3 до потери, S4 после, S5 последняя
            self.assertIn(name, kept)
            self.assertTrue((self.folder.suspect_path / name).is_file())
        self.assertTrue(any("потеря данных повторилась" in line for line in autobackup.status_view()["lines"]))

    def held_staging(self):
        """Б29-1: временное имя .incomplete-* не удаляется (файл держит другая программа)."""
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if autobackup.INCOMPLETE_RE.match(path.name):
                raise PermissionError(32, "держит другая программа")
            return real(path, *args, **kwargs)
        return mock.patch.object(Path, "unlink", unlink)

    def assert_second_name_goes_next_time(self, moment):
        left = [p for p in self.folder.path.iterdir() if autobackup.INCOMPLETE_RE.match(p.name)]
        self.assertEqual(len(left), 1, "второе имя осталось")
        self.assertFalse(any("незаконченные" in line for line in autobackup.status_view()["lines"]))
        self.launch(moment)
        self.assertFalse([p for p in self.folder.path.iterdir() if autobackup.INCOMPLETE_RE.match(p.name)])

    def test_held_staging_after_new_copy_is_not_a_failure(self):
        """Б29-1, _publish: копия опубликована, временное имя не удалилось — резерв удался, второе имя уберёт
        следующий запуск, в пределе оно не считается."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        with self.held_staging():
            result = self.launch(local(monday, 12, 0), db_backup_max_gb=0.000001)
        self.assertEqual(result["state"], "added", result)
        self.assertEqual(self.names(), ["state-2030-03-04.sqlite3"])
        self.assertFalse(autobackup.Folder(self.main).load_status().get("last_failure"))
        self.assert_second_name_goes_next_time(local(monday + timedelta(days=1), 12, 0))

    def test_held_staging_after_same_day_replacement_is_not_a_failure(self):
        """Б29-1, _replace: замена копии того же дня удалась, временное имя не удалилось — не отказ."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.write(local(monday + timedelta(days=1), 3, 59))         # 03:59 — ещё понедельник
        with self.held_staging():
            result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(result["state"], "replaced", result)
        self.assertEqual(autobackup._sha256(self.folder.path / "state-2030-03-04.sqlite3"),
                         self.manifest()["copies"][-1]["sha256"])
        self.assertFalse(autobackup.Folder(self.main).load_status().get("last_failure"))
        self.assert_second_name_goes_next_time(local(monday + timedelta(days=2), 12, 0))

    def test_held_staging_after_suspect_copy_is_not_a_publish_failure(self):
        """Б29-1, _keep_suspect: подозрительная отложена, временное имя не удалилось — итог «suspect», не «publish»;
        второе имя отложенной копии уберёт следующий запуск."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.write(local(monday, 11, 0))
        self.launch(local(monday, 12, 0))
        store = storage.open_store(self.main)
        try:
            store.db.execute("UPDATE local_users SET created_at=?, updated_at=? WHERE display_name='u2'",
                             ("2030-03-03T08:00:00+00:00",) * 2)
        finally:
            store.close()
        with self.held_staging():
            result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(result["state"], "suspect", result)
        self.assertEqual(autobackup.Folder(self.main).load_status()["last_failure"]["kind"], "suspect")
        self.assertEqual(len(self.manifest()["suspect"]), 1)
        self.assert_second_name_goes_next_time(local(monday + timedelta(days=2), 9, 0))

    def test_same_counts_and_time_with_other_data_is_not_a_restore(self):
        """T266b-3: другая база с теми же числами строк и временем последней записи, что у известной копии, но с
        другими данными — не восстановление: копия подозрительная."""
        monday = date(2030, 3, 4)
        with self.counted_users():
            for day in range(3):
                self.write(local(monday + timedelta(days=day), 10, 0))
                self.launch(local(monday + timedelta(days=day), 12, 0))
            before = self.names()
            other = self.base / "other.sqlite3"
            shutil.copyfile(self.folder.path / "state-2030-03-05.sqlite3", other)    # копия вторника …
            store = storage.open_store(other)
            try:                                                          # … с другими данными, числа и время те же
                store.db.execute("UPDATE local_users SET display_name='чужой' WHERE display_name='u1'")
            finally:
                store.close()
            self.restore(other, "10000000-0000-4000-8000-000000000008")
            result = self.launch(local(monday + timedelta(days=3), 9, 0))
        self.assertEqual(result["state"], "suspect")
        self.assertEqual(self.names(), before)

    def test_restore_needs_the_other_tables_to_match_too(self):
        """T266c-1: семь основных таблиц совпали с известной копией (у синтетики они пусты), но в других таблицах
        (пользователи) данные иные — не восстановление: копия подозрительная."""
        monday = date(2030, 3, 4)
        for day in range(3):
            self.write(local(monday + timedelta(days=day), 10, 0))
            self.launch(local(monday + timedelta(days=day), 12, 0))
        before = self.names()
        other = self.base / "other.sqlite3"
        shutil.copyfile(self.folder.path / "state-2030-03-05.sqlite3", other)
        store = storage.open_store(other)
        try:
            store.db.execute("UPDATE local_users SET display_name='чужой' WHERE display_name='u1'")
        finally:
            store.close()
        self.restore(other, "10000000-0000-4000-8000-000000000007")
        result = self.launch(local(monday + timedelta(days=3), 9, 0))
        self.assertEqual(result["state"], "suspect")
        self.assertEqual(self.names(), before)

    def test_edit_without_new_time_is_caught_within_three_workdays(self):
        """T266c-2: правка существующей строки без новой отметки времени и без смены числа строк — до снимка не
        видна, но не дольше STALE_DAYS рабочих дней: тогда снимок и сверка по отпечатку."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.assertEqual(self.launch(local(monday, 12, 0))["state"], "added")
        self.sql(("UPDATE local_users SET display_name='правка' WHERE display_name='u1'", ()))
        states = [self.launch(local(monday + timedelta(days=day), 12, 0))["state"]
                  for day in range(1, autobackup.STALE_DAYS + 1)]
        self.assertIn("replaced", states, states)
        self.assertEqual(states[-1], "replaced", "через STALE_DAYS рабочих дней — снимок")
        self.assertEqual(self.launch(local(monday + timedelta(days=autobackup.STALE_DAYS + 1), 12, 0))["state"],
                         "unchanged")
        self.assertEqual(self.launch(local(monday + timedelta(days=2 * autobackup.STALE_DAYS + 1), 12, 0))["state"],
                         "unchanged", "снимок сверки без изменений не сохраняется")

    def test_leftover_second_name_is_removed_and_other_leftovers_are_shown(self):
        """T266c-3: обрыв между публикацией и удалением временного имени — второе имя той же копии убирается;
        незаконченный файл, который не копия описи, остаётся, учитывается в пределе и показывается человеку."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        copy = self.folder.path / self.names()[0]
        second = self.folder.path / f"{copy.name}.incomplete-{'a' * 32}"
        os.link(copy, second)
        stray = self.folder.path / f"state-2030-03-05.sqlite3.incomplete-{'b' * 32}"
        stray.write_bytes(b"x" * 5000)
        os.utime(stray, (stray.stat().st_atime - 7200, stray.stat().st_mtime - 7200))    # остался давно
        self.write(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 12, 0))["state"], "added")
        self.assertFalse(second.exists(), "второе имя той же копии убрано")
        self.assertTrue(copy.exists())
        self.assertTrue(stray.exists(), "чужой незаконченный файл не удаляется")
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("незаконченн" in line for line in lines), lines)
        manifest = self.folder.load_manifest()
        limit = sum(entry["size"] for entry in manifest["copies"]) + 5000
        self.assertIsNone(autobackup.rotate(self.folder, manifest, limit))
        self.assertEqual(autobackup.rotate(self.folder, manifest, limit - 1), {"kind": "small_limit"},
                         "остаток считается в пределе")

    def test_clean_copy_of_the_same_day_is_not_replaced_by_a_damaged_one(self):
        """T266b-1: единственная копия без повреждённых правок — за этот же рабочий день; новая копия дня с
        повреждёнными правками её не вытесняет: чистая остаётся на диске и в описи."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.assertEqual(self.launch(local(monday, 12, 0))["state"], "added")
        clean = self.manifest()["copies"][0]
        self.write(local(monday, 18, 0))
        real = storage.finish_snapshot

        def damaged(*args, **kwargs):
            report = real(*args, **kwargs)
            return {**report, "damaged_copies": [{"scope": "document"}]}
        with mock.patch.object(storage, "finish_snapshot", damaged):
            self.launch(local(monday + timedelta(days=1), 9, 0))
        copies = self.manifest()["copies"]
        kept = [entry for entry in copies if entry["sha256"] == clean["sha256"]]
        self.assertEqual(len(kept), 1, "чистая копия в описи")
        self.assertNotIn("damaged_copies", kept[0])
        self.assertEqual(autobackup._sha256(self.folder.path / kept[0]["name"]), clean["sha256"], "и на диске")
        self.assertTrue(any(entry.get("damaged_copies") for entry in copies), "новая копия тоже сохранена")
        autobackup.recover(self.folder, self.folder.load_manifest())   # опись читается
        self.write(local(monday + timedelta(days=1), 10, 0))
        with mock.patch.object(storage, "finish_snapshot", damaged):
            self.assertEqual(self.launch(local(monday + timedelta(days=2), 9, 0))["state"], "added")
        self.assertIn(clean["sha256"], [entry["sha256"] for entry in self.manifest()["copies"]])

    def test_crash_while_keeping_the_clean_copy_does_not_lose_it(self):
        """T266b-1: обрыв после публикации новой копии с повреждёнными правками, до описи — следующий запуск доводит
        замену и оставляет чистую копию под вторым именем, а не удаляет её."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        clean = self.manifest()["copies"][0]
        self.write(local(monday, 18, 0))
        real_finish, real_save = storage.finish_snapshot, self.folder.save_manifest
        calls = []

        class Crash(BaseException):
            pass

        def damaged(*args, **kwargs):
            return {**real_finish(*args, **kwargs), "damaged_copies": [{"scope": "document"}]}

        def save(manifest):
            calls.append(1)
            if len(calls) == 2:                                       # 1 — «заменяется», 2 — после публикации
                raise Crash
            real_save(manifest)
        with mock.patch.object(storage, "finish_snapshot", damaged), \
                mock.patch.object(autobackup.Folder, "save_manifest", side_effect=lambda m: save(m)), \
                self.assertRaises(Crash):
            self.launch(local(monday + timedelta(days=1), 9, 0))
        manifest = self.folder.load_manifest()
        autobackup.recover(self.folder, manifest)
        kept = [entry for entry in manifest["copies"] if entry["sha256"] == clean["sha256"]]
        self.assertEqual(len(kept), 1)
        self.assertEqual(autobackup._sha256(self.folder.path / kept[0]["name"]), clean["sha256"])
        self.assertEqual(manifest["aside_pending"], [])

    def test_unreadable_base_is_reported_not_called_busy(self):
        """T266b-5: базу не удалось прочитать для проверки — неудача видна человеку и не называется занятостью."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.write(local(monday + timedelta(days=1), 10, 0))
        unread = {"ok": None, "reason": "read", "messages": [], "seconds": 0.0}
        dbguard._forget_all()
        with mock.patch.object(dbguard, "quick_check", return_value=unread):
            result = self.launch(local(monday + timedelta(days=1), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "unverified"))
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("не удалось прочитать" in line for line in lines), lines)
        dbguard._forget_all()
        busy = {"ok": None, "reason": "busy", "messages": [], "seconds": 0.0}
        with mock.patch.object(dbguard, "quick_check", return_value=busy):
            self.assertEqual(self.launch(local(monday + timedelta(days=1), 13, 0))["state"], "busy")

    def test_daily_step_does_not_write_into_the_base(self):
        """T266-14: база с непустым -wal без соединений (после обрыва) — шаг запуска журнал не вносит: основной файл
        и -wal побайтно прежние."""
        import sqlite3
        source = self.base / "src.sqlite3"
        storage.initialize(source, initial_display_name="Тест").close()
        db = sqlite3.connect(source)
        db.execute("PRAGMA wal_autocheckpoint=0")
        stamp = "2030-03-04T07:00:00+00:00"
        db.execute("INSERT INTO local_users VALUES ('00000000-0000-4000-8000-000000000099', 'w', ?, ?)",
                   (stamp, stamp))
        db.commit()
        os.remove(self.main)
        shutil.copyfile(source, self.main)
        shutil.copyfile(str(source) + "-wal", str(self.main) + "-wal")
        db.close()
        wal = Path(str(self.main) + "-wal")
        main_before, wal_before = self.main.read_bytes(), wal.read_bytes()
        self.assertGreater(len(wal_before), 0)
        self.assertEqual(self.launch(local(date(2030, 3, 4), 12, 0))["state"], "added")
        self.assertEqual(self.main.read_bytes(), main_before)
        self.assertEqual(wal.read_bytes(), wal_before)
        copy = storage.open_snapshot_readonly(self.folder.path / "state-2030-03-04.sqlite3")
        try:
            self.assertEqual(copy.db.execute("SELECT count(*) FROM local_users WHERE display_name='w'").fetchone()[0],
                             1, "запись из -wal — в копии")
        finally:
            copy.close()

    def test_future_time_does_not_hide_changes(self):
        """T266-15: запись с датой из будущего — копии каждый рабочий день по дню снятия, человек предупреждён."""
        monday = date(2030, 3, 4)
        self.write(local(monday + timedelta(days=30), 10, 0))          # часы были сбиты вперёд
        self.assertEqual(self.launch(local(monday, 12, 0))["state"], "added")
        self.assertEqual(self.names(), ["state-2030-03-04.sqlite3"])
        self.write(local(monday, 13, 0))                                 # изменение «раньше» максимума
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 9, 0))["state"], "added")
        self.assertEqual(self.names(), ["state-2030-03-04.sqlite3", "state-2030-03-05.sqlite3"])
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("из будущего" in line for line in lines), lines)
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 15, 0))["state"], "done_today")

    def test_no_copy_at_all_is_reported(self):
        """T266-16: база менялась, а копий нет ни одной (каждый запуск — «busy») — самопроверка говорит об этом."""
        monday = date(2030, 3, 4)
        busy = {"ok": None, "reason": "busy", "messages": [], "seconds": 0.0}
        with mock.patch.object(dbguard, "quick_check", return_value=busy):
            for day in range(0, 9, 3):
                self.write(local(monday + timedelta(days=day), 10, 0))
                self.assertEqual(self.launch(local(monday + timedelta(days=day), 12, 0))["state"], "busy")
        report = autobackup.self_check_report(now=local(monday + timedelta(days=10), 12, 0), tz=TZ)
        self.assertTrue(any("нет ни одного" in line for line in report["lines"]), report["lines"])
        fresh = autobackup.self_check_report(now=local(monday + timedelta(days=6), 12, 0), tz=TZ)
        self.assertFalse(any("нет ни одного" in line for line in fresh["lines"]), "запись сегодня — ещё не повод")

    def test_failure_that_cannot_be_recorded_goes_to_the_log(self):
        """T266-3: состояние не записалось (диск полон) — неудача видна хотя бы в журнале."""
        import contextlib
        import io
        self.folder.prepare()
        err = io.StringIO()
        with mock.patch.object(autobackup.Folder, "save_status", side_effect=OSError(28, "no space")), \
                contextlib.redirect_stderr(err):
            self.folder.record_failure("publish")
        self.assertIn("publish", err.getvalue())

    def test_unchanged_keeps_question_and_failure(self):
        """T266-11 и T264-6: запуск без изменений не снимает вопрос о пределе и прежнюю неудачу."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        status = self.folder.load_status()
        status["question"] = {"kind": "limit", "count": 9, "oldest_workday": "2030-03-01", "limit_gb": 1.0,
                              "needed_gb": 1.2}
        status["last_failure"] = {"kind": "delete", "at": "2030-03-04T12:00:00+00:00"}
        self.folder.save_status(status)
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 9, 0))["state"], "unchanged")
        status = self.folder.load_status()
        self.assertEqual(status["question"]["kind"], "limit")
        self.assertEqual(status["last_failure"]["kind"], "delete")
        self.assertEqual(status["checked_workday"], "2030-03-05")

    def test_replaced_copy_that_cannot_be_deleted_stays_listed(self):
        """S266-1: прежняя копия, которую не удалось удалить, остаётся в описи и в пределе и удаляется потом."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.write(local(monday, 18, 0))
        real = autobackup.Folder.delete_copy

        def busy(folder, name, size, sha256):
            if ".replaced-" in name:
                raise PermissionError("held by another program")
            return real(folder, name, size, sha256)
        with mock.patch.object(autobackup.Folder, "delete_copy", busy):
            result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "delete"))
        pending = self.manifest()["aside_pending"]
        self.assertEqual(len(pending), 1)
        self.assertTrue((self.folder.path / pending[0]["name"]).exists())
        self.assertEqual(self.names(), ["state-2030-03-04.sqlite3"])
        manifest = self.folder.load_manifest()
        limit = sum(entry["size"] for entry in manifest["copies"]) + pending[0]["size"] - 1
        with mock.patch.object(autobackup.Folder, "delete_copy", busy):
            self.assertEqual(autobackup.rotate(self.folder, manifest, limit), {"kind": "small_limit"},
                             "остаток считается в пределе")
        self.write(local(monday + timedelta(days=1), 10, 0))
        with mock.patch.object(autobackup.Folder, "delete_copy", busy):
            self.assertEqual(self.launch(local(monday + timedelta(days=2), 9, 0))["state"], "added")
        self.assertEqual(self.folder.load_status()["last_failure"]["kind"], "delete", "пока лежит — неудача видна")
        self.write(local(monday + timedelta(days=2), 10, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=3), 9, 0))["state"], "added")
        self.assertEqual(self.manifest()["aside_pending"], [])
        self.assertFalse([p for p in self.folder.path.iterdir() if ".replaced-" in p.name])
        self.assertNotIn("last_failure", self.folder.load_status())

    def test_cleanup_of_newest_hypotheses_is_not_suspect(self):
        """j: очистка гипотез (законное удаление) — время последней записи откатилось, но копия не подозрительная."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        later = {"last_write": "2030-03-04T15:00:00+00:00", "last_kept_write": "2030-03-04T09:00:00+00:00",
                 "counts": {}}
        cleaned = {"last_write": "2030-03-04T09:00:00+00:00", "last_kept_write": "2030-03-04T09:00:00+00:00",
                   "counts": {}}
        self.assertFalse(autobackup.suspicious(later, cleaned), "ушло только время гипотез")
        lost = dict(cleaned, last_kept_write="2030-03-04T08:00:00+00:00", last_write="2030-03-04T08:00:00+00:00")
        self.assertTrue(autobackup.suspicious(later, lost), "ушла и другая запись — подозрительно")
        store = storage.open_store_readonly(self.main)
        try:
            facts = autobackup.summary(store.db)
        finally:
            store.close()
        self.assertEqual(facts["last_kept_write"], facts["last_write"])
        self.assertIn(("hypotheses", "created_at"), autobackup.TIME_COLUMNS, "запись гипотез — по-прежнему изменение")

    def test_restore_of_an_older_copy_adds_a_copy_once(self):
        """p: восстановили не самую свежую копию — новая копия встаёт свежей (день снятия), без «не удалось
        сохранить» при каждом запуске; прежние копии не заменяются."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        older = self.base / "older.sqlite3"
        shutil.copyfile(self.main, older)
        self.write(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 12, 0))["state"], "added")
        store = storage.open_store(older)                         # «восстановление»: новая установка
        try:
            user = store.db.execute("SELECT current_user_id FROM installations").fetchone()[0]
            store.db.execute("UPDATE installations SET active=0")
            store.db.execute("INSERT INTO installations VALUES (?, ?, 1)",
                             ("10000000-0000-4000-8000-000000000003", user))
        finally:
            store.close()
        os.replace(older, self.main)
        before = self.names()
        result = self.launch(local(monday + timedelta(days=3), 9, 0))
        self.assertEqual(result["state"], "added", result)
        self.assertEqual(self.names(), before + ["state-2030-03-07.sqlite3"])
        self.assertEqual(self.launch(local(monday + timedelta(days=4), 9, 0))["state"], "unchanged")
        self.assertNotIn("last_failure", self.folder.load_status())

    def test_count_limit_question_does_not_offer_gigabytes(self):
        """l: скольжение из-за предела 10 копий (не гигабайт) — свой вопрос, без «поднять предел»."""
        manifest = {"copies": [{"name": f"state-2030-03-{i + 1:02d}.sqlite3", "size": 100, "sha256": "0" * 64,
                                "last_write": f"2030-03-{i + 1:02d}T10:00:00+00:00",
                                "workday": f"2030-03-{i + 1:02d}"} for i in range(11)],
                    "thin_pointer": 1, "thin_done": True}
        deleted = []
        folder = mock.Mock(delete_copy=lambda name, size, sha: deleted.append(name))
        with mock.patch.object(autobackup, "_set_aside_changed", return_value=False), \
                mock.patch.object(autobackup, "leftovers", return_value=[]):     # файлов нет: без сверки и остатков
            self.assertEqual(autobackup.rotate(folder, manifest, 10 ** 9), {"kind": "count"})
        self.assertEqual(len(deleted), 1)
        view = autobackup._question_view({"kind": "count"}, manifest, self.config)
        self.folder.prepare()
        self.folder.save_status({"question": view})
        line = autobackup.status_view()["lines"][0]
        self.assertIn("больше программа не держит", line)
        self.assertNotIn("ГБ", line)

    def test_raise_starts_a_new_thinning_pass(self):
        """m: после «поднять предел» прореживание идёт новым проходом, а не скольжением сразу."""
        self.folder.prepare()
        self.folder.save_manifest({"version": 1, "copies": [], "thin_pointer": 7, "thin_done": True, "suspect": []})
        self.folder.save_status({"question": {"kind": "limit", "count": 9, "oldest_workday": "2030-03-01",
                                              "limit_gb": 1.0, "needed_gb": 1.2}})
        with mock.patch("settings.update"), mock.patch("settings.load_config", return_value={"db_backup_max_gb": 1.0}):
            autobackup.answer("raise", 2)
        manifest = self.manifest()
        self.assertEqual((manifest["thin_done"], manifest["thin_pointer"]), (False, 1))

    def test_rollback_of_time_makes_copy_suspect_and_deletes_nothing(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.write(local(monday, 11, 0))
        self.launch(local(monday, 12, 0))
        store = storage.open_store(self.main)
        try:                                     # «тихая порча»: последняя запись исчезла, строение файла цело
            store.db.execute("UPDATE local_users SET created_at=?, updated_at=? WHERE display_name='u2'",
                             ("2030-03-03T08:00:00+00:00",) * 2)
            store.db.execute("UPDATE local_users SET display_name='u2b' WHERE display_name='u1'")
        finally:
            store.close()
        self.write(local(monday, 9, 0))           # новая запись раньше прежней последней
        before = self.names()
        result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(result["state"], "suspect")
        self.assertEqual(self.names(), before)
        self.assertEqual(len(list(self.folder.suspect_path.iterdir())), 1)
        view = autobackup.status_view()
        self.assertTrue(any("подозрительная" in line for line in view["lines"]))

    def test_damaged_base_takes_no_copy(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.write(local(monday + timedelta(days=1), 10, 0))
        with mock.patch.object(dbguard, "quick_check", return_value={"ok": False, "messages": ["x"], "seconds": 0}):
            dbguard._forget_all()
            self.assertEqual(self.launch(local(monday + timedelta(days=2), 9, 0))["state"], "damaged")
        self.assertEqual(len(self.names()), 1)
        self.assertTrue(any("целостности" in line for line in autobackup.status_view()["lines"]))

    def test_broken_manifest_stops_without_deleting(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.folder.manifest_path.write_text("{не json", encoding="utf-8")
        self.write(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=2), 9, 0))["state"], "failed")
        self.assertTrue((self.folder.path / "state-2030-03-04.sqlite3").exists())
        self.assertTrue(any("опись" in line for line in autobackup.status_view()["lines"]))

    def test_rotation_on_real_copies_n_plus_two_and_foreign_files(self):
        start = date(2030, 3, 4)
        self.write(local(start, 10, 0))
        self.launch(local(start, 12, 0))
        size = self.manifest()["copies"][0]["size"]
        limit = (size * 5 + size // 2) / autobackup.GIB                 # помещается 5 копий
        foreign = {"notes.txt": b"note", "state-2030-01-01.sqlite3.bak": b"bak"}
        for name, body in foreign.items():
            (self.folder.path / name).write_bytes(body)
        other = self.main.parent / "db-backups" / "state-before-hypotheses-20300101T000000Z.sqlite3"
        other.write_bytes(b"other kind of backup")
        for number in range(1, 7):                                    # всего 7 копий = N + 2
            day = start + timedelta(days=number)
            self.write(local(day, 10, 0))
            self.launch(local(day, 12, 0), db_backup_max_gb=limit)
        days = [entry["workday"][-2:] for entry in self.manifest()["copies"]]
        self.assertEqual(days, ["04", "06", "08", "09", "10"], "И-1а при N = 5: шаги 1 3 5 6 7")
        for name, body in foreign.items():
            self.assertEqual((self.folder.path / name).read_bytes(), body)
        self.assertEqual(other.read_bytes(), b"other kind of backup")

    def test_second_process_skips_while_locked(self):
        self.write(local(date(2030, 3, 4), 10, 0))
        holder = autobackup.Folder(self.main)
        holder.prepare()
        self.assertTrue(holder.try_lock())
        try:
            self.assertEqual(self.launch(local(date(2030, 3, 4), 12, 0))["state"], "locked")
        finally:
            holder.unlock()
        self.assertEqual(self.launch(local(date(2030, 3, 4), 12, 5))["state"], "added")

    def test_snapshot_is_taken_before_start_returns(self):
        """Снимок — синхронно при запуске (до первой записи процесса и переходов схемы), доводка — в фоне."""
        self.write(local(date(2030, 3, 4), 10, 0))
        import threading
        gate, seen = threading.Event(), {}
        real = storage.finish_snapshot

        def slow(staged, **kwargs):
            seen["size"] = Path(staged).stat().st_size
            gate.wait(10)
            return real(staged, **kwargs)
        with mock.patch.object(storage, "finish_snapshot", side_effect=slow):
            result = autobackup.start_daily(now=local(date(2030, 3, 4), 12, 0), tz=TZ, config=self.config)
            self.assertEqual(result["state"], "started")
            staged = [p for p in self.folder.path.iterdir() if ".incomplete-" in p.name]
            self.assertEqual(len(staged), 1)
            self.assertGreater(staged[0].stat().st_size, 0)
            self.write(local(date(2030, 3, 4), 13, 0))               # запись после старта в копию не попадает
            gate.set()
            for thread in threading.enumerate():
                if thread.name == "autobackup":
                    thread.join(30)
        self.assertEqual(self.manifest()["copies"][0]["last_write"], local(date(2030, 3, 4), 10, 0)
                         .astimezone(timezone.utc).isoformat())

    def test_question_and_answers(self):
        copies_dir = self.folder
        copies_dir.prepare()
        status = {"question": {"kind": "limit", "count": 9, "oldest_workday": "2030-03-01", "limit_gb": 1.0,
                               "needed_gb": 1.2}}
        copies_dir.save_status(status)
        copies_dir.save_manifest({"version": 1, "copies": [], "thin_pointer": 7, "thin_done": True, "suspect": []})
        view = autobackup.status_view()
        self.assertTrue(any("достигли предела 1 ГБ" in line for line in view["lines"]))
        self.assertEqual(autobackup.answer("keep")["answered"], "keep")
        self.assertIsNotNone(autobackup.status_view()["question"], "«оставить» — спросить при следующем запуске")
        autobackup.answer("thin")
        manifest = self.manifest()
        self.assertEqual((manifest["thin_done"], manifest["thin_pointer"]), (False, 1))
        self.assertIsNone(autobackup.status_view()["question"])
        with mock.patch("settings.update") as update, \
                mock.patch("settings.load_config", return_value={"db_backup_max_gb": 1.0}):
            with self.assertRaises(ValueError):
                autobackup.answer("raise", 0.5)
            autobackup.answer("raise", 2)
        update.assert_called_once_with(db_backup_max_gb=2.0)
        with self.assertRaises(ValueError):
            autobackup.answer("delete-everything")

    def test_self_check_lines(self):
        self.write(local(date(2030, 3, 4), 10, 0))
        self.launch(local(date(2030, 3, 4), 12, 0))
        report = selfcheck.run(tests=False, repo=False, morph=False)
        self.assertEqual(report["database"]["autobackup"]["copies"], 1)
        self.assertTrue(report["ok"])
        self.write(local(date(2030, 3, 12), 10, 0))
        lines = autobackup.self_check_report(tz=TZ)["lines"]
        self.assertTrue(any("нет уже 8 дн." in line for line in lines), lines)

    def test_switched_off(self):
        self.write(local(date(2030, 3, 4), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 4), 12, 0), db_backup_auto=False)["state"], "off")
        self.assertFalse(self.folder.path.exists())


if __name__ == "__main__":
    unittest.main()
