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
import threading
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
            with closing(sqlite3.connect(source, check_same_thread=False)) as writer, \
                    closing(sqlite3.connect(source, timeout=0.05)) as reader:
                writer.execute("CREATE TABLE sample (value INTEGER)")
                writer.execute("INSERT INTO sample VALUES (17)")
                writer.commit()
                reader.row_factory = sqlite3.Row
                store = storage.Store(reader)
                writer.execute("BEGIN EXCLUSIVE")
                # При регрессии дедлайна снять блокировку, чтобы тест упал, а не завис.
                release_lock = threading.Timer(5, writer.rollback)
                release_lock.start()
                try:
                    with self.assertRaisesRegex(storage.SnapshotTimeout, "deadline exceeded"):
                        store.snapshot_into(staged, timeout=0.1)
                    self.assertFalse(staged.exists())
                finally:
                    release_lock.cancel()
                    release_lock.join()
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
        """T269c-4: копия описи изменила размер — она откладывается как изменившаяся, опись не объявляется сломанной.
        T294-8: recover (до чтения базы) её не переносит — это делает set_aside_resized после сверки."""
        copies = FakeCopies(self)
        for number in range(1, 4):
            copies.step(number, 9 * copies.size)
        first = copies.folder.path / copies.manifest["copies"][0]["name"]
        first.write_bytes(first.read_bytes() + b"tail")
        manifest = copies.folder.load_manifest()
        autobackup.recover(copies.folder, manifest)
        self.assertTrue(first.is_file(), "до сверки базы не перенесена")
        self.assertEqual(manifest["suspect"], [])
        self.assertTrue(autobackup.set_aside_resized(copies.folder, manifest))
        manifest = copies.folder.load_manifest()
        self.assertEqual([e["step"] for e in manifest["copies"]], [2, 3])
        self.assertEqual([e["reason"] for e in manifest["suspect"]], ["changed"])

    def test_missing_copy_is_noted_and_the_pass_stays_on_the_same_copy(self):
        """M-a: файл копии пропал — запись уходит в missing, опись не объявляется сломанной, ничего не удаляется;
        проход прореживания продолжается с той же копии (указатель сдвинут вместе со списком)."""
        copies = FakeCopies(self)
        for number in range(1, 12):
            copies.step(number, 9 * copies.size)                        # 1 3 5 6 7 8 9 10 11, следующая жертва — 6
        gone = copies.manifest["copies"][1]
        (copies.folder.path / gone["name"]).unlink()
        files = sorted(p.name for p in copies.folder.path.glob("state-*.sqlite3"))
        autobackup.recover(copies.folder, copies.manifest)
        self.assertEqual([e["step"] for e in copies.manifest["copies"]], [1, 5, 6, 7, 8, 9, 10, 11])
        self.assertEqual([e["name"] for e in copies.manifest["missing"]], [gone["name"]])
        self.assertEqual(sorted(p.name for p in copies.folder.path.glob("state-*.sqlite3")), files, "ничего не удалено")
        self.assertEqual(copies.folder.load_manifest()["missing"][0]["workday"], gone["workday"], "и в описи на диске")
        copies.step(12, 9 * copies.size)
        self.assertEqual(copies.step(13, 9 * copies.size), [1, 5, 7, 8, 9, 10, 11, 12, 13])

    def test_not_a_file_under_the_name_of_a_copy_still_stops(self):
        """Под именем копии не обычный файл — неопределённость: остановка, как раньше, ничего не тронуто."""
        copies = FakeCopies(self)
        for number in range(1, 4):
            copies.step(number, 9 * copies.size)
        first = copies.folder.path / copies.manifest["copies"][0]["name"]
        first.unlink()
        first.mkdir()
        with self.assertRaises(autobackup.ManifestError):
            autobackup.recover(copies.folder, copies.folder.load_manifest())
        self.assertEqual(len(copies.folder.load_manifest()["copies"]), 3)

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

    def test_snapshot_timeout_has_its_own_status(self):
        now = local(date(2030, 3, 4), 12)
        with mock.patch.object(storage.Store, "snapshot_into", side_effect=storage.SnapshotTimeout):
            self.assertEqual(self.launch(now), {"state": "failed", "kind": "snapshot_timeout"})
        self.assertEqual(self.folder.load_status()["last_failure"]["kind"], "snapshot_timeout")
        lines = autobackup.self_check_report(self.main, now=now, tz=TZ)["lines"]
        self.assertIn("истекло время ожидания копии базы", " ".join(lines))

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

    def test_empty_database_gets_first_backup_without_duplicate_next_day(self):
        empty_path = self.base / "empty.sqlite3"
        storage.initialize(empty_path).close()
        monday = date(2030, 3, 4)
        with mock.patch.object(paths, "STATE_DB", empty_path):
            self.assertEqual(self.launch(local(monday, 12, 0))["state"], "added")
            self.assertEqual(self.launch(local(monday + timedelta(days=1), 9, 0))["state"], "unchanged")
        folder = autobackup.Folder(empty_path)
        self.assertEqual([entry["name"] for entry in folder.load_manifest()["copies"]],
                         ["state-2030-03-04.sqlite3"])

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

    def test_copy_of_other_size_is_not_set_aside_before_the_base_is_checked(self):
        """T294-8: копия другого размера, а база пересоздана — до сверки store_id файл не переносится в suspect (под
        именем копии может лежать чужой файл): вопрос о другой базе, файл на месте; та же база — отложена, как
        прежде (T269c-4), и в этот раз ничего не удаляется."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        target = self.folder.path / "state-2030-03-04.sqlite3"
        body = target.read_bytes() + b"tail"
        target.write_bytes(body)
        saved = self.base / "saved"
        saved.mkdir()
        for item in self.base.glob("state.sqlite3*"):
            shutil.copy2(item, saved / item.name)
        self.recreate_base()
        self.write(local(monday + timedelta(days=1), 10, 0))
        result = self.launch(local(monday + timedelta(days=1), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "other_base"))
        self.assertEqual(target.read_bytes(), body, "файл на месте")
        self.assertFalse(self.folder.suspect_path.exists() and list(self.folder.suspect_path.iterdir()))
        for suffix in ("", "-wal", "-shm"):                             # прежнюю базу вернули
            Path(str(self.main) + suffix).unlink(missing_ok=True)
        for item in saved.iterdir():
            shutil.copy2(item, self.base / item.name)
        dbguard._forget_all()
        result = self.launch(local(monday + timedelta(days=1), 13, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "changed"))
        suspect = self.manifest()["suspect"]
        self.assertEqual([entry["reason"] for entry in suspect], ["changed"])
        self.assertEqual((self.folder.suspect_path / suspect[0]["name"]).read_bytes(), body)

    def resized_copy(self):
        """Одна копия, её файл стал другого размера. -> (путь, байты)."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        target = self.folder.path / "state-2030-03-04.sqlite3"
        body = target.read_bytes() + b"tail"
        target.write_bytes(body)
        self.write(local(monday + timedelta(days=1), 10, 0))
        return target, body

    def test_changed_copy_is_not_set_aside_into_a_linked_suspect_folder(self):
        """T294-12: папка suspect — ссылка или junction: изменившаяся копия туда не переносится (могла бы уйти за пределы
        папки резервов) — неудача set_aside, файл на месте, в описи без незаконченного шага."""
        target, body = self.resized_copy()
        self.folder.suspect_path.mkdir()
        real = autobackup._is_link
        with mock.patch.object(autobackup, "_is_link", lambda path: Path(path).name == "suspect" or real(path)):
            result = self.launch(local(date(2030, 3, 5), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "set_aside"))
        self.assertEqual(target.read_bytes(), body)
        self.assertEqual(list(self.folder.suspect_path.iterdir()), [])
        self.assertFalse(any("setting_aside" in entry for entry in self.manifest()["copies"]))
        self.assertTrue(any("не удалось отложить" in line for line in autobackup.status_view()["lines"]))

    def test_copy_that_changes_right_before_the_move_is_not_set_aside(self):
        """T294-12: файл копии изменился между решением отложить и переносом — повторная проверка прямо перед os.rename
        его не переносит: неудача set_aside, файл на месте; следующий запуск решает заново."""
        target, body = self.resized_copy()
        real, calls = autobackup._safe_suspect, []

        def swap(folder):
            calls.append(1)
            if len(calls) == 2:                   # вторая проверка папки — прямо перед повторной проверкой файла
                target.write_bytes(body + b"more")
            return real(folder)
        with mock.patch.object(autobackup, "_safe_suspect", swap):
            result = self.launch(local(date(2030, 3, 5), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "set_aside"))
        self.assertEqual(target.read_bytes(), body + b"more")
        self.assertEqual(list(self.folder.suspect_path.iterdir()), [])
        result = self.launch(local(date(2030, 3, 5), 13, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "changed"))
        self.assertEqual([(self.folder.suspect_path / entry["name"]).read_bytes()
                          for entry in self.manifest()["suspect"]], [body + b"more"])

    def interrupted_replacement(self, keep):
        """Обрыв замены после публикации новой копии: в описи запись replacing, новая на месте. -> (запись, байты)."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        manifest = self.manifest()
        entry = manifest["copies"][0]
        entry["replacing"] = {"aside": entry["name"] + ".replaced-" + "ab" * 16, "new": dict(entry), "keep": keep}
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return entry, (self.folder.path / entry["name"]).read_bytes()

    def test_lost_previous_copy_after_an_interrupted_replacement_is_not_silently_dropped(self):
        """T294-13: обрыв замены, новая копия на месте, а прежней .replaced-* (которую надо было сохранить) нет — она не
        снимается с описи молча: неподтверждённая, строка человеку, удаления остановлены; вернули — снова копия."""
        entry, body = self.interrupted_replacement(keep=True)
        aside = self.folder.path / entry["replacing"]["aside"]
        self.write(local(date(2030, 3, 5), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 5), 12, 0))["state"], "added")
        manifest = self.manifest()
        self.assertEqual([item["name"] for item in manifest["unconfirmed_asides"]], [aside.name])
        self.assertTrue(autobackup.deletions_paused(manifest))
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("после прерванной замены нет на месте" in line for line in lines), lines)
        aside.write_bytes(body)                                         # вернули на место
        self.write(local(date(2030, 3, 6), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 6), 12, 0))["state"], "added")
        manifest = self.manifest()
        self.assertEqual(manifest.get("unconfirmed_asides"), [])
        self.assertIn(aside.name, [item["name"] for item in manifest["copies"]])
        self.assertFalse(any("после прерванной замены" in line for line in autobackup.status_view()["lines"]))

    def test_previous_copy_that_is_a_link_or_changed_is_unconfirmed_not_dropped(self):
        """T294-13: прежняя .replaced-* — ссылка или изменилась: не принимается, не удаляется, не снимается молча —
        неподтверждённая. Та, что шла под удаление и пропала, — просто снята: удалять больше нечего."""
        entry, body = self.interrupted_replacement(keep=False)
        aside = self.folder.path / entry["replacing"]["aside"]
        aside.write_bytes(body + b"x")
        real = autobackup._is_link
        with mock.patch.object(autobackup, "_is_link", lambda path: ".replaced-" in Path(path).name or real(path)):
            self.write(local(date(2030, 3, 5), 10, 0))
            self.launch(local(date(2030, 3, 5), 12, 0))
        manifest = self.manifest()
        self.assertEqual([item["name"] for item in manifest["unconfirmed_asides"]], [aside.name])
        self.assertEqual((aside.read_bytes(), manifest["aside_pending"]), (body + b"x", []))
        manifest["unconfirmed_asides"] = []
        aside.unlink()
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        entry, body = self.interrupted_replacement(keep=False)
        self.launch(local(date(2030, 3, 6), 12, 0))
        manifest = self.manifest()
        self.assertEqual((manifest.get("unconfirmed_asides"), manifest["aside_pending"]), ([], []))
        self.assertFalse(autobackup.deletions_paused(manifest))

    def test_returned_previous_copy_of_the_old_base_does_not_join_the_new_rotation(self):
        """T294-14: прежняя копия после прерванной замены пропала, человек подтвердил новую базу, файл вернули позже —
        её база сверяется: копия прежней базы не встаёт в ротацию новой (там её могли бы удалить), а остаётся в
        ожидании удаления, где копия чужой базы не удаляется."""
        entry, body = self.interrupted_replacement(keep=True)
        aside = self.folder.path / entry["replacing"]["aside"]
        self.write(local(date(2030, 3, 5), 10, 0))
        self.launch(local(date(2030, 3, 5), 12, 0))
        self.assertEqual(len(self.manifest()["unconfirmed_asides"]), 1)
        self.recreate_base()
        self.write(local(date(2030, 3, 6), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 6), 12, 0)).get("kind"), "other_base")
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        self.assertEqual(self.launch(local(date(2030, 3, 6), 13, 0))["state"], "added")
        aside.write_bytes(body)                                         # вернули прежнюю копию прежней базы
        for day in range(7, 10):
            self.write(local(date(2030, 3, day), 10, 0))
            self.assertEqual(self.launch(local(date(2030, 3, day), 12, 0))["state"], "added")
        manifest = self.manifest()
        self.assertNotIn(aside.name, [item["name"] for item in manifest["copies"]])
        self.assertEqual([item["name"] for item in manifest["aside_pending"]], [aside.name])
        self.assertEqual(manifest.get("unconfirmed_asides"), [])
        self.assertEqual(aside.read_bytes(), body, "копия прежней базы цела")

    def test_kept_previous_copy_is_never_deleted_when_its_base_becomes_known(self):
        """T294-15: возвращённая сохраняемая прежняя копия, чья база при возврате не определилась, ждёт с признаком keep;
        когда база определилась и совпала с текущей — она снова копия в ротации под вторым именем, а не удалена."""
        entry, body = self.interrupted_replacement(keep=True)
        manifest = self.manifest()
        for item in (manifest["copies"][0], manifest["copies"][0]["replacing"]["new"]):
            item["summary"].pop("store_id")
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        aside = self.folder.path / entry["replacing"]["aside"]
        self.write(local(date(2030, 3, 5), 10, 0))
        self.launch(local(date(2030, 3, 5), 12, 0))
        self.assertEqual(len(self.manifest()["unconfirmed_asides"]), 1)
        aside.write_bytes(body)                                         # вернули
        real = storage.open_snapshot_readonly

        def unreadable(path):
            if ".replaced-" in Path(path).name:
                raise OSError("не читается")
            return real(path)
        self.write(local(date(2030, 3, 6), 10, 0))
        with mock.patch.object(storage, "open_snapshot_readonly", unreadable):
            self.launch(local(date(2030, 3, 6), 12, 0))
        pending = self.manifest()["aside_pending"]
        self.assertEqual(([item["name"] for item in pending], pending[0].get("keep")), ([aside.name], True))
        self.write(local(date(2030, 3, 7), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 7), 12, 0))["state"], "added")
        manifest = self.manifest()
        self.assertEqual(manifest["aside_pending"], [])
        self.assertIn(aside.name, [item["name"] for item in manifest["copies"]])
        self.assertEqual(aside.read_bytes(), body, "сохраняемая копия не удалена")

    def kept_pending(self, *, present, store_id=None):
        """Копия дня снята; в ожидании удаления — сохраняемая прежняя копия за 2030-03-03 (keep) и, если present, её файл
        (байты нынешней копии). -> (опись, сохраняемая, store_id текущей базы)."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        manifest = self.folder.load_manifest()
        copy = manifest["copies"][0]
        kept = self.folder.path / ("state-2030-03-03.sqlite3.replaced-" + "ab" * 16)
        if present:
            kept.write_bytes((self.folder.path / copy["name"]).read_bytes())
        manifest["aside_pending"] = [{"name": kept.name, "size": copy["size"], "sha256": copy["sha256"],
                                      **({"store_id": store_id} if store_id else {}), "keep": True,
                                      "kept": dict(copy)}]
        self.folder.save_manifest(manifest)
        return manifest, kept, copy["summary"]["store_id"]

    def test_lost_kept_copy_stops_deletions_in_the_same_pass(self):
        """T294-16: сохраняемая прежняя копия в ожидании удаления пропала — пауза удалений вступает сразу: в этом же
        проходе не удаляются ни другие прежние копии .replaced-* (даже стоящие в описи раньше неё), ни вторые имена."""
        manifest, kept, current = self.kept_pending(present=False)
        copy = manifest["copies"][0]
        doomed = self.folder.path / ("state-2030-03-02.sqlite3.replaced-" + "cd" * 16)
        doomed.write_bytes((self.folder.path / copy["name"]).read_bytes())
        twin = self.folder.path / (copy["name"] + ".incomplete-" + "ef" * 16)
        os.link(self.folder.path / copy["name"], twin)
        manifest["aside_pending"].insert(0, {"name": doomed.name, "size": copy["size"], "sha256": copy["sha256"],
                                             "store_id": current})
        autobackup.finish_deletions(self.folder, manifest, current)
        self.assertEqual([item["name"] for item in manifest["unconfirmed_asides"]], [kept.name])
        self.assertTrue(doomed.exists(), "другая прежняя копия в этом проходе не удалена")
        self.assertTrue(twin.exists(), "второе имя в этом проходе не удалено")
        self.assertEqual([item["name"] for item in self.manifest()["aside_pending"]], [doomed.name])

    def test_lost_kept_copy_is_not_dropped_when_the_base_changes(self):
        """T294-17: сохраняемая прежняя копия в ожидании удаления пропала, затем человек подтвердил новую базу — запись
        не снимается молча при переносе копий прежней базы: неподтверждённая, строка человеку, удаления остановлены."""
        _, kept, _ = self.kept_pending(present=False)
        self.recreate_base()
        self.write(local(date(2030, 3, 5), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 5), 12, 0)).get("kind"), "other_base")
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        manifest = self.manifest()
        self.assertEqual([item["name"] for item in manifest["unconfirmed_asides"]], [kept.name])
        self.assertTrue(manifest["unconfirmed_asides"][0]["keep"])
        self.assertTrue(autobackup.deletions_paused(manifest))
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("за 2030-03-03 после прерванной замены нет на месте" in line for line in lines), lines)

    def test_kept_copy_waiting_for_its_base_is_explained_to_the_person(self):
        """T294-18: сохраняемая прежняя копия ждёт в описи, потому что её база другая (или не прочиталась), — человек
        видит, что ждёт и как выйти, и в проходе с новой копией, и без неё; это не «не удалось удалить»."""
        _, kept, _ = self.kept_pending(present=True, store_id="другая-база")
        self.write(local(date(2030, 3, 5), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 5), 12, 0))["state"], "added")
        for later in (False, True):               # проход с новой копией, затем проход без неё
            if later:
                self.assertEqual(self.launch(local(date(2030, 3, 6), 12, 0))["state"], "unchanged")
            lines = autobackup.status_view()["lines"]
            self.assertTrue(any("сохраняемая прежняя копия за 2030-03-03" in line and "попросите помощи" in line
                                for line in lines), lines)
            self.assertFalse(any(autobackup.FAILURES["delete"] in line for line in lines), lines)
        self.assertTrue(kept.exists())
        self.assertEqual([item["name"] for item in self.manifest()["aside_pending"]], [kept.name])

    def test_suspicious_copy_is_not_published_into_a_linked_suspect_folder(self):
        """O294-4: папка suspect — ссылка или junction: подозрительная копия туда не публикуется (set_aside)."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        manifest = self.folder.load_manifest()
        staged = self.folder.path / ("state-2030-03-05.sqlite3.incomplete-" + "12" * 16)
        staged.write_bytes(b"synthetic")
        self.folder.suspect_path.mkdir()
        real = autobackup._is_link
        with mock.patch.object(autobackup, "_is_link", lambda path: Path(path).name == "suspect" or real(path)), \
                self.assertRaises(autobackup.Failure) as failed:
            autobackup._keep_suspect(self.folder, manifest, staged, {**manifest["copies"][0], "workday": "2030-03-05"})
        self.assertEqual(failed.exception.kind, "set_aside")
        self.assertEqual((list(self.folder.suspect_path.iterdir()), manifest["suspect"]), ([], []))

    def test_link_in_place_of_the_previous_copy_is_not_moved_back(self):
        """T294-9: после обрыва замены на месте .replaced-* ссылка (содержимое как у копии) — она не возвращается под
        имя копии и не признаётся копией: шаг останавливается, ничего не перенесено; свой файл — возвращается."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.write(local(monday, 18, 0))

        class Crash(BaseException):
            pass
        with mock.patch.object(storage, "_publish_new", side_effect=Crash), self.assertRaises(Crash):
            self.launch(local(monday + timedelta(days=1), 9, 0))
        aside = next(p for p in self.folder.path.iterdir() if ".replaced-" in p.name)
        real = autobackup._is_link
        with mock.patch.object(autobackup, "_is_link", lambda path: ".replaced-" in Path(path).name or real(path)):
            result = self.launch(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "manifest"))
        self.assertTrue(aside.is_file(), "ссылка (подмена) не перенесена")
        self.assertFalse((self.folder.path / "state-2030-03-04.sqlite3").exists(), "под именем копии ничего нет")
        self.assertIn("replacing", self.manifest()["copies"][0])
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 11, 0))["state"], "replaced")
        self.assertFalse([p for p in self.folder.path.iterdir() if ".replaced-" in p.name])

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

    def test_pruning_never_deletes_a_copy_set_aside_as_changed(self):
        """Условие Архитектора к T294-8: копия, отложенная как изменившаяся (файл не совпал с описью — мог быть чужим),
        прореживанием отложенных не удаляется, даже если она между первой и последней подозрительной."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        manifest = self.folder.load_manifest()
        clean = manifest["copies"][0]
        self.folder.suspect_path.mkdir(exist_ok=True)
        entries = []
        for number, reason in enumerate((None, "changed", None), start=1):
            name = f"state-2030-03-0{4 + number}-{number:08x}.sqlite3"
            target = self.folder.suspect_path / name
            target.write_bytes(f"копия {number}".encode())
            entry = {"name": name, "size": target.stat().st_size, "sha256": autobackup._sha256(target),
                     "taken_at": (datetime.fromisoformat(clean["taken_at"]) + timedelta(hours=number)).isoformat(),
                     "summary": {"counts": {}, "last_write": None}}
            if reason:
                entry["reason"] = reason
            entries.append(entry)
        manifest["suspect"] = list(entries)
        names = [entry["name"] for entry in entries]
        autobackup._prune_suspects(self.folder, manifest)
        self.assertEqual([entry["name"] for entry in manifest["suspect"]], names)
        self.assertTrue(all((self.folder.suspect_path / name).is_file() for name in names))

    def test_pruning_and_second_names_wait_while_a_copy_is_unconfirmed(self):
        """O294-1 (P5, P1): пока копия прежней базы не подтверждена, прореживание отложенных и уборка вторых имён
        .incomplete-* ничего не удаляют."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        manifest = self.folder.load_manifest()
        clean = manifest["copies"][0]
        manifest["previous"] = [{**clean, "folder": "previous-abababab", "unconfirmed": True}]
        self.folder.suspect_path.mkdir(exist_ok=True)
        entries = []
        for number in range(1, 4):
            name = f"state-2030-03-0{4 + number}-{number:08x}.sqlite3"
            target = self.folder.suspect_path / name
            target.write_bytes(f"копия {number}".encode())
            entries.append({"name": name, "size": target.stat().st_size, "sha256": autobackup._sha256(target),
                            "taken_at": (datetime.fromisoformat(clean["taken_at"]) +
                                         timedelta(hours=number)).isoformat(),
                            "summary": {"counts": {}, "last_write": None}})
        manifest["suspect"] = list(entries)
        autobackup._prune_suspects(self.folder, manifest)
        self.assertEqual(len(manifest["suspect"]), 3, "прореживание ждёт")
        self.assertTrue(all((self.folder.suspect_path / entry["name"]).is_file() for entry in entries))
        twin = self.folder.path / (clean["name"] + ".incomplete-" + "ef" * 16)
        os.link(self.folder.path / clean["name"], twin)
        autobackup.finish_deletions(self.folder, manifest, clean["summary"]["store_id"])
        self.assertTrue(twin.exists(), "второе имя не убрано, пока удаления остановлены")
        manifest["previous"] = []
        autobackup.finish_deletions(self.folder, manifest, clean["summary"]["store_id"])
        self.assertFalse(twin.exists(), "без паузы второе имя убирается")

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

    def test_missing_copy_does_not_stop_backups_and_is_shown(self):
        """M-a: пропал файл копии из описи — резерв идёт дальше, человек видит, какой копии нет; остальные целы."""
        monday = date(2030, 3, 4)
        for number in range(2):
            self.write(local(monday + timedelta(days=number), 10, 0))
            self.launch(local(monday + timedelta(days=number), 12, 0))
        (self.folder.path / "state-2030-03-04.sqlite3").unlink()
        self.write(local(monday + timedelta(days=2), 10, 0))
        moment = local(monday + timedelta(days=2), 12, 0)
        self.assertEqual(self.launch(moment)["state"], "added")
        self.assertEqual(self.names(), ["state-2030-03-05.sqlite3", "state-2030-03-06.sqlite3"])
        self.assertEqual(self.files().count("state-2030-03-05.sqlite3"), 1)
        self.assertEqual([e["workday"] for e in self.manifest()["missing"]], ["2030-03-04"])
        lines = autobackup.status_view(now=moment, tz=TZ)["lines"]
        self.assertTrue(any("нет на месте копии за 2030-03-04" in line for line in lines), lines)
        self.assertNotIn("last_failure", self.folder.load_status())
        self.assertTrue(any("нет на месте" in line for line in autobackup.self_check_report(now=moment, tz=TZ)["lines"]))
        later = autobackup.status_view(now=moment + timedelta(days=30), tz=TZ)
        self.assertTrue(any("нет на месте" in line for line in later["lines"]), "X-3: сама строка не гаснет")
        self.assertEqual(later["question"], {"kind": "missing"})
        files = self.files()
        self.assertEqual(autobackup.answer("forget_missing"), {"answered": "forget_missing"})
        view = autobackup.status_view(now=moment, tz=TZ)
        self.assertFalse(any("нет на месте" in line for line in view["lines"]), "человек ответил «Понятно»")
        self.assertIsNone(view["question"])
        self.assertEqual((self.files(), self.manifest().get("missing")), (files, None))

    def test_returned_copy_goes_back_into_the_manifest(self):
        """X-3: пропавшую копию вернули на место — она снова в описи на своём месте, строки нет; под её именем
        другой файл — ничего не меняется и не удаляется."""
        monday = date(2030, 3, 4)
        for number in range(3):
            self.write(local(monday + timedelta(days=number), 10, 0))
            self.launch(local(monday + timedelta(days=number), 12, 0))
        gone = self.folder.path / "state-2030-03-05.sqlite3"
        kept = gone.read_bytes()
        gone.unlink()
        moment = local(monday + timedelta(days=3), 12, 0)
        self.launch(moment)
        self.assertEqual([e["workday"] for e in self.manifest()["missing"]], ["2030-03-05"])
        gone.write_bytes(kept[:-1] + bytes([kept[-1] ^ 1]))
        self.launch(moment)
        self.assertEqual(len(self.names()), 2)
        self.assertTrue(gone.is_file(), "чужой файл под именем копии не тронут")
        self.assertTrue(any("нет на месте" in line for line in autobackup.status_view(now=moment, tz=TZ)["lines"]))
        gone.write_bytes(kept)
        self.launch(moment)
        self.assertEqual([name[-10:-8] for name in self.names()], ["04", "05", "06"])
        self.assertEqual(self.manifest()["missing"], [])
        view = autobackup.status_view(now=moment, tz=TZ)
        self.assertFalse(any("нет на месте" in line for line in view["lines"]))
        self.assertIsNone(view["question"])

    def test_interrupted_replacement_with_both_files_gone_is_missing_not_a_stop(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        manifest = self.manifest()
        entry = manifest["copies"][0]
        entry["replacing"] = {"aside": entry["name"] + ".replaced-" + "0" * 32, "new": dict(entry), "keep": False}
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        (self.folder.path / entry["name"]).unlink()
        self.write(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=2), 9, 0))["state"], "added")
        self.assertEqual(self.names(), ["state-2030-03-05.sqlite3"])
        self.assertEqual(len(self.manifest()["missing"]), 1)

    def six_copies_with_one_failed_deletion(self):
        """Пять копий в пределе, шестая вытесняет одну, но unlink копии один раз отказывает (файл держит антивирус)."""
        start = date(2030, 3, 4)
        self.write(local(start, 10, 0))
        self.launch(local(start, 12, 0))
        size = self.manifest()["copies"][0]["size"]
        self.config["db_backup_max_gb"] = (size * 5 + size // 2) / autobackup.GIB
        for number in range(1, 5):
            self.write(local(start + timedelta(days=number), 10, 0))
            self.launch(local(start + timedelta(days=number), 12, 0))
        self.write(local(start + timedelta(days=5), 10, 0))
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if autobackup.NAME_RE.match(path.name):
                raise PermissionError(32, "держит другая программа")
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", unlink):
            result = self.launch(local(start + timedelta(days=5), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "delete"))
        self.assertEqual(len(self.names()), 6, "новая копия опубликована, вытесняемая осталась")
        self.assertEqual(self.folder.load_status()["last_failure"]["kind"], "delete")
        return start

    def test_failed_deletion_is_retried_at_the_next_launch_without_changes(self):
        """K-1: сорванное удаление повторяет следующий же запуск, даже если база не менялась."""
        start = self.six_copies_with_one_failed_deletion()
        self.assertEqual(self.launch(local(start + timedelta(days=5), 15, 0))["state"], "unchanged")
        self.assertEqual([name[-10:-8] for name in self.names()], ["04", "06", "07", "08", "09"])
        self.assertEqual(len([name for name in self.files() if autobackup.NAME_RE.match(name)]), 5)
        self.assertNotIn("last_failure", self.folder.load_status(), "удаление доведено — неудача снята")

    def test_no_space_after_failed_deletion_does_not_block_the_retry(self):
        """K-1: места для новой копии нет — сорванное удаление всё равно повторяется (ротация раньше проверки
        места), и следующий запуск снимает копию."""
        start = self.six_copies_with_one_failed_deletion()
        self.write(local(start + timedelta(days=6), 10, 0))
        with mock.patch.object(autobackup.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            result = self.launch(local(start + timedelta(days=6), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "space"))
        self.assertEqual(len(self.names()), 5, "вытесняемая удалена до отказа по месту")
        self.assertEqual(self.launch(local(start + timedelta(days=6), 13, 0))["state"], "added")
        self.assertEqual(len(self.names()), 5)

    def test_deletion_that_keeps_failing_does_not_stop_new_copies(self):
        """K-1 (у версии Sonnet — no_room навсегда): пока файл держат, копии снимаются, неудача видна."""
        start = self.six_copies_with_one_failed_deletion()
        self.write(local(start + timedelta(days=6), 10, 0))
        with mock.patch.object(autobackup.Folder, "delete_copy", side_effect=PermissionError(32, "держит")):
            result = self.launch(local(start + timedelta(days=6), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "delete"))
        self.assertEqual(len(self.names()), 7)
        self.assertIn("state-2030-03-10.sqlite3", self.names())

    def test_nothing_is_deleted_until_the_base_is_read_and_checked(self):
        """X-1, X-2: сорванное удаление в запасе, а база пересоздана или не читается — повтор удаления не идёт:
        лишняя копия прежней базы цела, пока неясно, та ли база."""
        start = self.six_copies_with_one_failed_deletion()
        before = self.copy_hashes()
        with mock.patch.object(autobackup, "last_write", side_effect=sqlite3.DatabaseError("database disk image")):
            result = self.launch(local(start + timedelta(days=6), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "error"))
        self.assertEqual(self.copy_hashes(), before, "база не прочиталась — ничего не удалено")
        self.recreate_base()
        self.write(local(start + timedelta(days=6), 10, 0))
        result = self.launch(local(start + timedelta(days=6), 13, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "other_base"))
        self.assertEqual((self.copy_hashes(), len(self.names())), (before, 6), "другая база — ничего не удалено")

    def test_failure_of_the_step_is_recorded_before_the_lock_is_released(self):
        """Смысл №288: неудача шага записывается под замком папки, замок снимается после."""
        self.write(local(date(2030, 3, 4), 10, 0))
        real, held = autobackup.Folder.record_failure, []

        def record(folder, kind, now=None):
            held.append(folder._lock is not None)
            return real(folder, kind, now)
        for error, kind in ((autobackup.Failure("space"), "space"), (RuntimeError("сбой"), "error")):
            with mock.patch.object(autobackup.Folder, "record_failure", record), \
                    mock.patch.object(autobackup, "_decide", side_effect=error):
                self.assertEqual(self.launch(local(date(2030, 3, 4), 12, 0)).get("kind"), kind)
            self.assertEqual(self.folder.load_status()["last_failure"]["kind"], kind)
        self.assertEqual(held, [True, True])
        self.assertTrue(self.folder.try_lock(), "замок после неудачи свободен")
        self.folder.unlock()

    def recreate_base(self):
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.main) + suffix).unlink(missing_ok=True)
        dbguard._forget_all()
        storage.initialize(self.main, initial_display_name="Тест").close()

    def copy_hashes(self, folder=None):
        folder = folder or self.folder.path
        return {p.name: autobackup._sha256(p) for p in folder.iterdir() if autobackup.NAME_RE.match(p.name)}

    def test_interrupted_publication_reports_unlisted_file_and_preserves_its_bytes(self):
        day = date(2030, 3, 4)
        self.write(local(day, 9))
        self.assertEqual(self.launch(local(day, 10))["state"], "added")
        manifest = self.manifest()
        entry = manifest["copies"][0]
        entry["pending"] = True
        self.folder.save_manifest(manifest)
        target = self.folder.path / entry["name"]
        bytes_outside_manifest = b"synthetic different file"
        target.write_bytes(bytes_outside_manifest)
        autobackup.recover(self.folder, manifest, local(day, 11))
        self.assertEqual(self.manifest()["copies"], [])
        self.assertEqual(target.read_bytes(), bytes_outside_manifest)
        lines = autobackup.status_view(self.main, now=local(day, 11), tz=TZ)["lines"]
        self.assertTrue(any("файлы с именами копий вне описи (1)" in line for line in lines), lines)
        manifest["previous"] = [entry]
        self.assertIsNone(autobackup.stray_copies_line(self.folder, manifest))

    def test_recreated_base_is_noticed_and_backed_up_on_the_same_workday(self):
        day = date(2030, 3, 4)
        self.write(local(day, 9))
        self.assertEqual(self.launch(local(day, 10))["state"], "added")
        before = self.copy_hashes()
        self.recreate_base()
        self.write(local(day, 11))
        self.assertEqual(self.launch(local(day, 12)), {"state": "failed", "kind": "other_base"})
        self.assertEqual(self.copy_hashes(), before)
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        self.assertEqual(self.launch(local(day, 13))["state"], "added")
        previous = self.folder.path / self.manifest()["previous"][0]["folder"]
        self.assertEqual(self.copy_hashes(previous), before)

    def test_missing_history_keeps_the_first_of_twenty_one_copies(self):
        start = date(2030, 3, 4)
        entries = [{"name": f"state-{start + timedelta(days=n)}.sqlite3"} for n in range(21)]
        manifest = {"copies": entries.copy(), "thin_pointer": 1}
        with mock.patch("sys.stderr"):
            for entry in entries:
                autobackup._note_missing(manifest, entry, local(start, 12))
        self.assertEqual([entry["name"] for entry in manifest["missing"]],
                         [entry["name"] for entry in entries])

    def test_recreated_base_does_not_push_out_copies_of_the_previous_one(self):
        """M-1: база пересоздана (другой store_id) — её копии не встают в одну ротацию с прежними: ни одна прежняя
        не удалена и не заменена, человек видит вопрос; по ответу прежние уходят в previous-*, резерв продолжается."""
        start = date(2030, 3, 4)
        for number in range(5):
            self.write(local(start + timedelta(days=number), 10, 0))
            self.launch(local(start + timedelta(days=number), 12, 0))
        size = self.manifest()["copies"][0]["size"]
        self.config["db_backup_max_gb"] = (size * 5 + size // 2) / autobackup.GIB
        before = self.copy_hashes()
        self.assertEqual(len(before), 5)
        self.recreate_base()
        self.write(local(start + timedelta(days=4), 20, 0))             # тот же рабочий день, что у последней копии
        for number in range(5, 9):
            self.write(local(start + timedelta(days=number), 10, 0))
            result = self.launch(local(start + timedelta(days=number), 12, 0))
            self.assertEqual((result["state"], result.get("kind")), ("failed", "other_base"))
        self.assertEqual(self.copy_hashes(), before, "прежние копии целы, новых среди них нет")
        self.assertEqual(len(self.names()), 5)
        view = autobackup.status_view()
        self.assertEqual(view["question"]["kind"], "other_base")
        self.assertTrue(any("не та" in line for line in view["lines"]), view["lines"])
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}) as step:
            self.assertEqual(autobackup.answer("new_base"), {"answered": "new_base", "step": "started"})
        step.assert_called_once()
        self.assertIsNone(autobackup.status_view()["question"])
        manifest = self.manifest()
        kept = self.folder.path / manifest["previous"][0]["folder"]
        self.assertEqual((manifest["copies"], len(manifest["previous"])), ([], 5))
        self.assertEqual(self.copy_hashes(kept), before, "прежние копии — в своей подпапке, байт в байт")
        self.assertEqual(self.copy_hashes(), {})
        for number in range(9, 17):                                     # новая база: свой проход прореживания
            self.write(local(start + timedelta(days=number), 10, 0))
            self.assertEqual(self.launch(local(start + timedelta(days=number), 12, 0))["state"], "added")
        self.assertEqual(len(self.names()), 5)
        self.assertEqual(self.copy_hashes(kept), before, "ротация новой базы прежние копии не трогает")
        self.assertNotIn("last_failure", self.folder.load_status())

    def test_question_about_another_base_goes_when_the_previous_base_is_back(self):
        """M-1: прежнюю базу вернули на место — вопрос и неудача сняты, кнопка не уведёт годные копии."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        saved = self.base / "saved"
        saved.mkdir()
        for item in self.base.glob("state.sqlite3*"):
            shutil.copy2(item, saved / item.name)
        self.recreate_base()
        self.write(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=2), 9, 0)).get("kind"), "other_base")
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.main) + suffix).unlink(missing_ok=True)
        for item in saved.iterdir():
            shutil.copy2(item, self.base / item.name)
        dbguard._forget_all()
        self.assertNotEqual(self.launch(local(monday + timedelta(days=2), 10, 0))["state"], "failed")
        status = self.folder.load_status()
        self.assertNotIn("question", status)
        self.assertNotIn("last_failure", status)
        self.assertEqual(self.names(), ["state-2030-03-04.sqlite3"])

    def test_crash_while_moving_previous_copies_is_completed(self):
        """M-1: обрыв посреди переноса прежних копий — следующий запуск доводит; новая копия с тем же именем дня
        не путается с прежней."""
        start = date(2030, 3, 4)
        for number in range(3):
            self.write(local(start + timedelta(days=number), 10, 0))
            self.launch(local(start + timedelta(days=number), 12, 0))
        before = self.copy_hashes()
        self.recreate_base()
        self.write(local(start + timedelta(days=2), 20, 0))
        self.assertEqual(self.launch(local(start + timedelta(days=3), 12, 0)).get("kind"), "other_base")

        class Crash(BaseException):
            pass
        real, calls = os.rename, []

        def rename(source, target):
            calls.append(source)
            if len(calls) == 2:
                raise Crash
            return real(source, target)
        with mock.patch.object(autobackup.os, "rename", rename), self.assertRaises(Crash):
            autobackup.answer("new_base")
        self.assertEqual(len(self.copy_hashes()), 2, "одна перенесена, две ещё на месте")
        self.assertEqual(self.launch(local(start + timedelta(days=3), 13, 0))["state"], "added")
        manifest = self.manifest()
        self.assertNotIn("retiring", manifest)
        self.assertEqual(self.copy_hashes(self.folder.path / manifest["previous"][0]["folder"]), before)
        self.assertEqual(self.names(), ["state-2030-03-06.sqlite3"])
        self.assertNotEqual(self.copy_hashes()["state-2030-03-06.sqlite3"], before["state-2030-03-06.sqlite3"])

    def other_base(self, copies=3):
        """Копии прежней базы, база пересоздана, запуск дал вопрос о другой базе. -> (первый день, суммы копий)."""
        start = date(2030, 3, 4)
        for number in range(copies):
            self.write(local(start + timedelta(days=number), 10, 0))
            self.launch(local(start + timedelta(days=number), 12, 0))
        before = self.copy_hashes()
        self.recreate_base()
        self.write(local(start + timedelta(days=copies), 10, 0))
        self.assertEqual(self.launch(local(start + timedelta(days=copies), 12, 0)).get("kind"), "other_base")
        return start, before

    def without_store_id(self):
        """Опись как у версии до сверки: в сводках копий нет store_id. -> store_id, стоявший в сводках."""
        manifest = self.manifest()
        known = {entry["summary"].pop("store_id") for entry in manifest["copies"]}
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return known.pop()

    def test_store_id_of_an_old_copy_is_read_from_its_file(self):
        """M-1: у копии, снятой до сверки, store_id читается из её файла: та же база — вопроса нет, поле записано."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        current = self.without_store_id()
        manifest = self.folder.load_manifest()
        with mock.patch.object(storage, "open_snapshot_readonly", side_effect=OSError("не читается")):
            self.assertIsNone(autobackup.copy_store_id(self.folder, manifest, manifest["copies"][0]), "неизвестно")
        self.write(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=2), 9, 0))["state"], "added")
        self.assertEqual([entry["summary"]["store_id"] for entry in self.manifest()["copies"]], [current] * 2)

    def test_base_recreated_before_the_first_launch_with_the_check_is_noticed(self):
        """M-1: опись без store_id, а база пересоздана ещё до первого запуска со сверкой — «принять текущий» было
        бы потерей прежних копий; store_id из файла свежей копии даёт вопрос, все копии целы."""
        start = date(2030, 3, 4)
        for number in range(3):
            self.write(local(start + timedelta(days=number), 10, 0))
            self.launch(local(start + timedelta(days=number), 12, 0))
        self.without_store_id()
        before = self.copy_hashes()
        self.recreate_base()
        for number in range(3, 6):
            self.write(local(start + timedelta(days=number), 10, 0))
            result = self.launch(local(start + timedelta(days=number), 12, 0))
            self.assertEqual((result["state"], result.get("kind")), ("failed", "other_base"))
        self.assertEqual((self.copy_hashes(), len(self.names())), (before, 3))

    def test_unreadable_newest_copy_does_not_switch_the_check_off(self):
        """G-1: опись без store_id, база пересоздана, файл свежей копии не читается — сверка идёт по следующей
        читаемой копии; не читается ни одна — шага и ротации нет, человеку строка; прежние копии целы."""
        start = date(2030, 3, 4)
        for number in range(3):
            self.write(local(start + timedelta(days=number), 10, 0))
            self.launch(local(start + timedelta(days=number), 12, 0))
        self.without_store_id()
        before = self.copy_hashes()
        self.recreate_base()
        self.write(local(start + timedelta(days=3), 10, 0))
        real = storage.open_snapshot_readonly

        def only_older(path):
            if Path(path).name == "state-2030-03-06.sqlite3":
                raise OSError("не читается")
            return real(path)
        for opener, kind in ((mock.Mock(side_effect=OSError("не читается")), "unknown_base"), (only_older, "other_base")):
            with mock.patch.object(storage, "open_snapshot_readonly", opener):
                result = self.launch(local(start + timedelta(days=3), 12, 0))
            self.assertEqual((result["state"], result.get("kind")), ("failed", kind))
            self.assertEqual((self.copy_hashes(), len(self.names())), (before, 3), kind)
            if kind == "unknown_base":
                self.assertTrue(any("не удалось проверить, та ли это база" in line
                                    for line in autobackup.status_view()["lines"]))

    def test_held_file_while_moving_previous_copies_is_named(self):
        """G-6: перенос копии прежней базы отказал (файл держит другая программа) — причина названа, ничего не
        удалено; следующий запуск доводит перенос."""
        _, before = self.other_base(copies=1)
        with mock.patch.object(autobackup.os, "rename", side_effect=PermissionError(32, "держит")):
            with mock.patch.object(autobackup, "start_daily") as step, self.assertRaisesRegex(storage.Busy, "занят"):
                autobackup.answer("new_base")
            step.assert_not_called()
            result = self.launch(local(date(2030, 3, 5), 13, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "move"))
        self.assertEqual(self.copy_hashes(), before)
        self.assertTrue(any("занят другой программой" in line for line in autobackup.status_view()["lines"]))
        self.assertEqual(self.launch(local(date(2030, 3, 5), 14, 0))["state"], "added")
        manifest = self.manifest()
        self.assertEqual(self.copy_hashes(self.folder.path / manifest["previous"][0]["folder"]), before)
        self.assertNotIn("unconfirmed", manifest["previous"][0])
        self.assertNotIn("question", self.folder.load_status())

    def test_answer_is_refused_while_the_manifest_is_unfinished(self):
        """Ответ «это новая база» при незаконченном шаге в описи не принимается: ничего не переносится."""
        _, before = self.other_base()
        manifest = self.manifest()
        manifest["copies"][1]["deleting"] = {"pointer": 1, "done": False}
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with mock.patch.object(autobackup, "start_daily") as step, self.assertRaises(storage.Busy):
            autobackup.answer("new_base")
        step.assert_not_called()
        self.assertEqual((self.copy_hashes(), self.manifest()), (before, manifest))
        self.assertEqual(autobackup.status_view()["question"]["kind"], "other_base")
        self.assertTrue(self.folder.try_lock(), "замок после отказа свободен")
        self.folder.unlock()
        del manifest["copies"][1]["deleting"]                           # G-4: запись .replaced-* не мешает
        manifest["aside_pending"] = [{"name": "state-2030-03-04.sqlite3.replaced-" + "0" * 32, "size": 1,
                                      "sha256": "0" * 64}]
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            self.assertEqual(autobackup.answer("new_base")["answered"], "new_base")
        after = self.manifest()
        # T294-1: файла этой записи нет — запись снята; лежащий файл перенёсся бы в previous-* (свой тест ниже)
        self.assertEqual((len(after["previous"]), after["aside_pending"]), (3, []))
        self.assertEqual(self.copy_hashes(self.folder.path / after["previous"][0]["folder"]), before)

    def test_move_of_previous_copies_is_checked_and_shown_by_the_files_in_place(self):
        """Перенос в previous-*: копии, которой не оказалось на месте, — строка человеку; при занятом имени копия
        уходит под запасное имя (сироты в auto нет, чужой файл цел); число «лежат отдельно» — по файлам на месте."""
        _, before = self.other_base()
        gone = (self.folder.path / "state-2030-03-04.sqlite3").read_bytes()
        (self.folder.path / "state-2030-03-04.sqlite3").unlink()        # пропала до переноса
        kept = self.folder.path / "previous-abababab"
        kept.mkdir()
        (kept / "state-2030-03-05.sqlite3").write_bytes(b"foreign file")
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}), \
                mock.patch.object(autobackup.uuid, "uuid4", return_value=mock.Mock(hex="ab" * 16)):
            autobackup.answer("new_base")
        self.assertEqual(self.copy_hashes(), {}, "в auto не осталось копий прежней базы")
        self.assertEqual((kept / "state-2030-03-05.sqlite3").read_bytes(), b"foreign file")
        spare = "state-2030-03-05.sqlite3." + before["state-2030-03-05.sqlite3"][:8]
        self.assertEqual({p.name: autobackup._sha256(p) for p in kept.iterdir() if p.name != "state-2030-03-05.sqlite3"},
                         {spare: before["state-2030-03-05.sqlite3"],
                          "state-2030-03-06.sqlite3": before["state-2030-03-06.sqlite3"]})
        self.assertEqual([entry["workday"] for entry in self.manifest()["previous"] if entry.get("unconfirmed")],
                         ["2030-03-04"])
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("копии прежней базы за 2030-03-04" in line and "нет на месте" in line for line in lines),
                        lines)
        self.assertTrue(any("копии прежней базы (2) лежат" in line for line in lines), lines)
        (kept / spare).unlink()
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("копии прежней базы (1) лежат" in line for line in lines), lines)
        stray = self.folder.path / "state-2030-03-04.sqlite3"           # G-2: файл вернули не туда — только строка
        stray.write_bytes(gone)
        self.assertEqual(self.launch(local(date(2030, 3, 7), 13, 0))["state"], "added")
        self.assertEqual((stray.read_bytes(), self.names()), (gone, ["state-2030-03-07.sqlite3"]))
        self.assertTrue(any("которого нет в описи" in line for line in autobackup.status_view()["lines"]))
        os.rename(stray, kept / stray.name)                             # вернули в подпапку — пометка и строка сняты
        self.launch(local(date(2030, 3, 7), 14, 0))
        self.assertFalse(any(entry.get("unconfirmed") for entry in self.manifest()["previous"]))
        lines = autobackup.status_view()["lines"]
        self.assertFalse(any("нет на месте" in line for line in lines), lines)
        self.assertTrue(any("копии прежней базы (2) лежат" in line for line in lines), lines)

    def test_copy_changed_before_the_move_is_not_moved_and_reported(self):
        """T294-3: файл под именем копии не совпал с описью (SHA-256) до переноса — это не наша копия: не перенесён в
        previous-*, не удалён, остался на месте; пометка unconfirmed и строка человеку."""
        self.other_base(copies=1)
        target = self.folder.path / "state-2030-03-04.sqlite3"
        changed = target.read_bytes()[:-1] + b"\0"
        changed = changed if changed != target.read_bytes() else changed[:-1] + b"\1"
        target.write_bytes(changed)
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        entry = self.manifest()["previous"][0]
        self.assertTrue(entry["unconfirmed"])
        self.assertEqual(target.read_bytes(), changed, "чужой файл остался на своём месте")
        self.assertEqual(list((self.folder.path / entry["folder"]).iterdir()), [], "в previous-* ничего не ушло")
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("не совпала с описью" in line and "не удаляет в этой папке и другие резервы" in line
                            for line in lines), lines)
        self.assertFalse(any("лежат в папке резервов отдельно" in line for line in lines), lines)

    def held_replaced_copy(self):
        """Копия дня заменена, прежняя .replaced-* не удалилась (файл держит другая программа). -> (путь, байты)."""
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
            self.assertEqual(self.launch(local(monday + timedelta(days=1), 9, 0)).get("kind"), "delete")
        pending = self.manifest()["aside_pending"]
        self.assertEqual(len(pending), 1)
        aside = self.folder.path / pending[0]["name"]
        return aside, aside.read_bytes()

    def test_replaced_copy_of_a_recreated_base_is_not_deleted_before_the_check(self):
        """T294-1: прежняя копия .replaced-* ждёт удаления, а базу пересоздали — запуск не удаляет её до чтения базы и
        сверки store_id: вопрос о другой базе, файл цел. По ответу «это новая база» она не удаляется, а уходит в
        previous-* вместе с копиями. Запись без store_id (как до этой сверки) — тоже."""
        aside, data = self.held_replaced_copy()
        manifest = self.manifest()
        del manifest["aside_pending"][0]["store_id"]
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.recreate_base()
        self.write(local(date(2030, 3, 5), 10, 0))
        result = self.launch(local(date(2030, 3, 6), 9, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "other_base"))
        self.assertEqual(aside.read_bytes(), data, "до сверки базы прежняя копия не удалена")
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        manifest = self.manifest()
        self.assertEqual((manifest["aside_pending"], aside.exists()), ([], False))
        moved = [entry for entry in manifest["previous"] if entry["name"] == aside.name]
        self.assertEqual(len(moved), 1)
        self.assertEqual((self.folder.path / moved[0]["folder"] / aside.name).read_bytes(), data)
        self.assertFalse(moved[0].get("unconfirmed"))
        self.assertEqual(self.launch(local(date(2030, 3, 6), 10, 0))["state"], "added")
        self.assertEqual((self.folder.path / moved[0]["folder"] / aside.name).read_bytes(), data)

    def test_replaced_copy_of_the_previous_base_moves_only_when_it_matches(self):
        """T294-1, T294-3 (условие Архитектора 30.11.2026): .replaced-* прежней базы переносится тем же _move_retired —
        только совпавший с описью по SHA-256; изменённый остаётся на месте с пометкой и строкой; .replaced-* без
        записи в описи не переносится и не удаляется — человеку строка."""
        aside, data = self.held_replaced_copy()
        changed = data[:-1] + (b"\1" if data[-1:] == b"\0" else b"\0")
        aside.write_bytes(changed)
        stray = self.folder.path / ("state-2030-03-03.sqlite3.replaced-" + "ab" * 16)
        stray.write_bytes(b"not listed")
        self.recreate_base()
        self.write(local(date(2030, 3, 5), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 6), 9, 0)).get("kind"), "other_base")
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        manifest = self.manifest()
        entry = next(item for item in manifest["previous"] if item["name"] == aside.name)
        self.assertTrue(entry["unconfirmed"])
        self.assertEqual((aside.read_bytes(), stray.read_bytes()), (changed, b"not listed"), "оба на месте")
        self.assertFalse((self.folder.path / entry["folder"] / aside.name).exists())
        lines = autobackup.status_view()["lines"]
        self.assertTrue(any("не совпала с описью" in line and "которого нет в описи" in line for line in lines), lines)
        self.assertTrue(any("прежние копии базы (1; имя оканчивается на .replaced-" in line for line in lines), lines)
        self.assertEqual(self.launch(local(date(2030, 3, 6), 10, 0))["state"], "added")
        self.assertEqual((aside.read_bytes(), stray.read_bytes()), (changed, b"not listed"))

    def test_replaced_copy_is_deleted_only_for_the_same_base(self):
        """T294-1: доудаление .replaced-* — только для копии той же базы, что прочитанная; store_id записи без поля —
        из её сверенного файла; другая или неизвестная база — файл не трогается."""
        aside, data = self.held_replaced_copy()
        manifest = self.folder.load_manifest()
        current = manifest["aside_pending"][0].pop("store_id")
        autobackup.finish_deletions(self.folder, manifest, "другая-база")
        autobackup.finish_deletions(self.folder, manifest, None)
        self.assertEqual(aside.read_bytes(), data)
        with mock.patch.object(storage, "open_snapshot_readonly", side_effect=OSError("не читается")):
            autobackup.finish_deletions(self.folder, manifest, current)
        self.assertEqual(aside.read_bytes(), data, "база копии неизвестна — не удалена")
        autobackup.finish_deletions(self.folder, manifest, current)
        self.assertEqual((aside.exists(), self.folder.load_manifest()["aside_pending"]), (False, []))

    def test_nothing_is_deleted_while_a_previous_copy_is_not_confirmed(self):
        """T294-4: перенос копии прежней базы не подтвердился — пока её не вернут, в папке ничего не удаляется: копии
        новой базы сверх предела остаются, замена того же дня сохраняет прежнюю под вторым именем, строка человеку
        правдива. Копию вернули в previous-* — пометка снята, ротация продолжается."""
        self.other_base(copies=1)
        lost = self.folder.path / "state-2030-03-04.sqlite3"
        data = lost.read_bytes()
        lost.unlink()                                                   # пропала до переноса
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        entry = self.manifest()["previous"][0]
        self.assertTrue(entry["unconfirmed"])
        self.assertEqual(self.launch(local(date(2030, 3, 5), 13, 0))["state"], "added")
        size = self.manifest()["copies"][0]["size"]
        self.config["db_backup_max_gb"] = (size * 4 + size // 2) / autobackup.GIB
        for day in range(6, 10):
            self.write(local(date(2030, 3, day), 10, 0))
            self.assertEqual(self.launch(local(date(2030, 3, day), 12, 0))["state"], "added")
        self.write(local(date(2030, 3, 9), 18, 0))                      # тот же рабочий день, что у свежей копии
        self.assertEqual(self.launch(local(date(2030, 3, 10), 9, 0))["state"], "replaced")
        names = self.names()
        self.assertEqual(len(names), 6, "ничего не удалено, прежняя копия дня — под вторым именем")
        self.assertTrue(any(".replaced-" in name for name in names))
        self.assertTrue(all((self.folder.path / name).is_file() for name in names))
        self.assertEqual(self.manifest()["aside_pending"], [])
        status = self.folder.load_status()
        self.assertNotIn("last_failure", status)
        self.assertTrue(any("не удаляет в этой папке и другие резервы" in line
                            for line in autobackup.status_view()["lines"]))
        # условие Архитектора 30.11.2026: «Понятно» (о пропавших) ни строку, ни остановку удалений не снимает — только
        # возврат копии; строка держится от запуска к запуску
        autobackup.answer("forget_missing")
        self.write(local(date(2030, 3, 10), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 11), 9, 0))["state"], "added")
        self.assertTrue(any("не удаляет в этой папке и другие резервы" in line
                            for line in autobackup.status_view()["lines"]))
        self.assertEqual(len(self.names()), 7, "и после «Понятно» ничего не удалено")
        (self.folder.path / entry["folder"] / entry["name"]).write_bytes(data)   # вернули в подпапку
        self.write(local(date(2030, 3, 11), 10, 0))
        self.assertEqual(self.launch(local(date(2030, 3, 12), 9, 0))["state"], "added")
        manifest = self.manifest()
        self.assertFalse(manifest["previous"][0].get("unconfirmed"))
        self.assertLessEqual(len(manifest["copies"]), 5, "удаления продолжились")
        self.assertLessEqual(sum(item["size"] for item in manifest["copies"]), size * 4 + size // 2)
        self.assertEqual((self.folder.path / entry["folder"] / entry["name"]).read_bytes(), data)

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
        with self.assertRaises(ValueError):
            autobackup.answer("new_base")                              # без вопроса о другой базе копии не уводятся
        self.assertNotIn("previous", self.manifest())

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
