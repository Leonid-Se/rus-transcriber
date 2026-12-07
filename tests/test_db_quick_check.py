"""БД-4(а): quick_check главной базы один раз на процесс, запрет записи при провале, часть самопроверки.

Только синтетика во временной папке: база создаётся заново, страница портится записью байтов в закрытый файл.
"""
import atexit
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-quick-check-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:                       # данные программы — во временную папку до любого импорта
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import dbguard  # noqa: E402
import hypstore  # noqa: E402
import paths  # noqa: E402
import recordings  # noqa: E402
import selfcheck  # noqa: E402
import storage  # noqa: E402


def make_store(path, users=400):
    """Синтетическая база: строки пользователей занимают десятки страниц одного дерева."""
    store = storage.initialize(path, initial_display_name="Тест")
    store.db.execute("BEGIN")
    for i in range(users):
        store.db.execute("INSERT INTO local_users VALUES (?, ?, ?, ?)",
                         (f"00000000-0000-4000-8000-{i:012d}", "имя " * 60,
                          "2026-11-28T00:00:00+00:00", "2026-11-28T00:00:00+00:00"))
    store.db.execute("COMMIT")
    store.close()                                    # последнее соединение: журнал внесён, -wal/-shm убраны


def damage_page(path):
    """Испортить заголовок страницы дерева local_users (не первую страницу схемы): тип страницы становится
    недопустимым. Файл закрыт, служебных файлов рядом нет."""
    db = sqlite3.connect(path)
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    root = db.execute("SELECT rootpage FROM sqlite_master WHERE name='local_users'").fetchone()[0]
    pages = [row[0] for row in db.execute("SELECT pageno FROM dbstat WHERE name='local_users' AND pagetype='leaf'")] \
        if _has_dbstat(db) else []
    db.close()
    target = max(pages) if pages else root
    with open(path, "r+b") as f:
        f.seek((target - 1) * page_size)
        f.write(b"\x7f" * 16)


def _has_dbstat(db):
    try:
        db.execute("SELECT 1 FROM dbstat LIMIT 1").fetchall()
        return True
    except sqlite3.OperationalError:
        return False


class QuickCheckTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="qc-", dir=_TMP))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.main = self.base / "state.sqlite3"
        patcher = mock.patch.object(paths, "STATE_DB", self.main)
        patcher.start()
        self.addCleanup(patcher.stop)
        dbguard._forget_all()
        self.addCleanup(dbguard._forget_all)

    def test_intact_and_damaged_page(self):
        make_store(self.main)
        self.assertIs(dbguard.quick_check(self.main)["ok"], True)
        damage_page(self.main)
        before = self.main.read_bytes()
        result = dbguard.quick_check(self.main)
        self.assertIs(result["ok"], False)
        self.assertTrue(result["messages"])
        self.assertEqual(self.main.read_bytes(), before, "живой читатель основной файл не меняет")

    def test_read_error_is_not_damage(self):
        """S264-2: «disk I/O error» и подобное — проверить не удалось, а не повреждение; не запоминается.
        T266-17: но и запись без проверки не идёт — эта запись откладывается (Unverified, не Damaged)."""
        make_store(self.main)

        class Unreadable:
            def execute(self, *args):
                raise sqlite3.OperationalError("disk I/O error")

            def close(self):
                pass

        with mock.patch.object(storage, "_connect_live_readonly", return_value=Unreadable()):
            self.assertIsNone(dbguard.quick_check(self.main)["ok"])
            with self.assertRaises(dbguard.Unverified) as refused:   # запись отложена, не «база повреждена»
                recordings.open_store()
            self.assertNotIsInstance(refused.exception, dbguard.Damaged)
        self.assertIsNone(dbguard.state())
        recordings.open_store().close()
        self.assertIs(dbguard.state()["ok"], True, "следующее открытие проверило заново")

    def test_open_error_without_damage_code_is_not_damage(self):
        cause = sqlite3.OperationalError("unable to open database file")
        error = storage.UnsupportedSchema("invalid or unsupported database")
        error.__cause__ = cause
        make_store(self.main)
        with mock.patch.object(storage, "_connect_live_readonly", side_effect=error):
            self.assertIsNone(dbguard.quick_check(self.main)["ok"])

    def test_self_check_failure_stops_writes(self):
        """T264-3: самопроверка нашла порчу после удачной проверки при открытии — запись тоже останавливается."""
        make_store(self.main)
        recordings.open_store().close()                          # успех запомнен
        damage_page(self.main)
        self.assertEqual(selfcheck.run_database()["state"], "damaged")
        with self.assertRaises(dbguard.Damaged):
            recordings.open_store()
        self.assertIs(dbguard.view()["ok"], False)

    def test_busy_base_is_not_refused(self):
        """T266-17: занятость — не отказ (очередь SQLite), отказывает только «не открылась / не прочиталась»."""
        make_store(self.main)
        busy = {"ok": None, "reason": "busy", "messages": [], "seconds": 0}
        with mock.patch.object(dbguard, "quick_check", return_value=busy):
            recordings.open_store().close()
        self.assertIsNone(dbguard.state())

    def test_self_check_does_not_say_ok_while_writes_stay_refused(self):
        """T264-1: провал запомнен (запись остановлена), свежая проверка прошла — самопроверка не «всё в порядке»."""
        make_store(self.main)
        bad = {"ok": False, "messages": ["database disk image is malformed"], "seconds": 0}
        with mock.patch.object(dbguard, "quick_check", return_value=bad):
            with self.assertRaises(dbguard.Damaged):
                recordings.open_store()
        report = dbguard.self_check_report()
        self.assertEqual((report["ok"], report["state"]), (False, "refused"))
        self.assertIn("Перезапустите программу", report["note"])
        self.assertFalse(selfcheck.run_database()["ok"])
        with self.assertRaises(dbguard.Damaged):
            recordings.open_store()

    def test_self_check_of_a_busy_base_still_says_writes_are_refused(self):
        """T264b-1: провал запомнен, свежая проверка не выполнена (база занята) — отказ записи не скрывается."""
        make_store(self.main)
        bad = {"ok": False, "messages": ["database disk image is malformed"], "seconds": 0}
        with mock.patch.object(dbguard, "quick_check", return_value=bad):
            with self.assertRaises(dbguard.Damaged):
                recordings.open_store()
        for reason in ("busy", "read"):
            with mock.patch.object(dbguard, "quick_check",
                                   return_value={"ok": None, "reason": reason, "messages": [], "seconds": 0}):
                report = dbguard.self_check_report()
            self.assertEqual((report["ok"], report["state"]), (False, "refused"), reason)
            self.assertIn("запись в неё остановлена", report["note"])
            self.assertIn("проверка сейчас не выполнена", report["note"])
            self.assertNotIn("свежая проверка сейчас прошла", report["note"])

    def test_result_of_a_file_replaced_during_the_check_is_not_kept(self):
        """T264-5: файл заменили посреди проверки — итог старого файла не привязывается к новому."""
        make_store(self.main)
        replacement = self.base / "replacement.sqlite3"
        make_store(replacement)
        bad = {"ok": False, "messages": ["database disk image is malformed"], "seconds": 0}
        good = {"ok": True, "messages": [], "seconds": 0}
        calls = []

        def check(path):
            calls.append(path)
            if len(calls) == 2:                          # на повторе провала файл подменяется
                os.replace(replacement, self.main)
            return bad if len(calls) <= 2 else good
        with mock.patch.object(dbguard, "quick_check", side_effect=check):
            recordings.open_store().close()              # новый файл проверен заново и цел — запись идёт
        self.assertIs(dbguard.state()["ok"], True)
        self.assertEqual(len(calls), 3)

    def test_failure_is_checked_again_before_it_is_remembered(self):
        make_store(self.main)
        bad = {"ok": False, "messages": ["database disk image is malformed"], "seconds": 0}
        good = {"ok": True, "messages": [], "seconds": 0}
        with mock.patch.object(dbguard, "quick_check", side_effect=[bad, good]) as checked:
            recordings.open_store().close()
        self.assertEqual(checked.call_count, 2)
        self.assertIs(dbguard.state()["ok"], True)
        dbguard._forget_all()
        with mock.patch.object(dbguard, "quick_check", side_effect=[bad, dict(bad)]):
            with self.assertRaises(dbguard.Damaged):
                recordings.open_store()

    def test_not_a_database(self):
        self.main.write_bytes(b"not a database at all" * 200)
        self.assertIs(dbguard.quick_check(self.main)["ok"], False)

    def test_damaged_main_refuses_writes_but_reads(self):
        make_store(self.main)
        damage_page(self.main)
        before = self.main.read_bytes()
        with self.assertRaises(dbguard.Damaged) as caught:
            recordings.open_store()
        self.assertIn("не прошла проверку целостности", str(caught.exception))
        with self.assertRaises(dbguard.Damaged):
            recordings.open_store(self.main)                     # тот же файл явным путём
        with self.assertRaises(dbguard.Damaged):
            hypstore._database_part(None, None, None, True, self.main)
        readonly = recordings.open_store(readonly=True)          # чтение работает: схема на первой странице цела
        readonly.close()
        self.assertEqual(self.main.read_bytes(), before, "отказ ничего не пишет в базу")
        self.assertFalse(dbguard.view()["ok"])
        self.assertIn("quick_check", dbguard.view()["message"])

    def test_checked_once_per_file(self):
        make_store(self.main)
        with mock.patch.object(dbguard, "quick_check", wraps=dbguard.quick_check) as checked:
            recordings.open_store().close()
            recordings.open_store().close()
        self.assertEqual(checked.call_count, 1)

    def test_other_database_file_is_not_checked(self):
        other = self.base / "other.sqlite3"
        make_store(other)
        with mock.patch.object(dbguard, "quick_check") as checked:
            recordings.open_store(other).close()
        checked.assert_not_called()
        self.assertIsNone(dbguard.ensure_checked(other))

    def test_new_file_at_the_same_path_is_checked_again(self):
        """Восстановление публикует другой файл под тем же именем: прежний провал к нему не относится."""
        make_store(self.main)
        damage_page(self.main)
        with self.assertRaises(dbguard.Damaged):
            recordings.open_store()
        good = self.base / "good.sqlite3"
        make_store(good)
        self.main.unlink()
        os.rename(good, self.main)
        recordings.open_store().close()

    def test_busy_is_not_remembered(self):
        make_store(self.main)
        with mock.patch.object(dbguard, "quick_check", return_value={"ok": None, "reason": "busy", "messages": [],
                                                                       "seconds": 0}) as checked:
            recordings.open_store().close()
            recordings.open_store().close()
        self.assertEqual(checked.call_count, 2)
        self.assertIsNone(dbguard.state())

    def test_self_check_part(self):
        self.assertEqual(selfcheck.run_database()["state"], "absent")
        make_store(self.main)
        report = selfcheck.run(tests=False, repo=False, morph=False)
        self.assertTrue(report["database"]["ok"])
        self.assertTrue(report["ok"])
        damage_page(self.main)
        report = selfcheck.run(tests=False, repo=False, morph=False)
        self.assertEqual(report["database"]["state"], "damaged")
        self.assertFalse(report["ok"])
        self.assertIn("database", report["summary"])
        self.assertNotIn(str(self.base), str(report["database"]), "без путей")
        self.assertNotIn("database", selfcheck.run(tests=False, repo=False, morph=False, database=False))

    def test_self_check_outside_program_does_not_import_paths(self):
        """K: установщик запускает selfcheck.py без RUS_TRANSCRIBER_DATA — paths не импортируется, база не та."""
        make_store(self.main)
        # папка без паспорта, как клон: в установленной копии иначе прочитался бы её настоящий паспорт
        with mock.patch.dict(sys.modules), mock.patch.object(selfcheck, "HERE", self.base):
            del sys.modules["paths"]
            part = selfcheck.run_database()
            self.assertNotIn("paths", sys.modules)
        self.assertEqual(part["state"], "not_checked")
        self.assertTrue(part["ok"])

    def test_damaged_text_names_the_restore_command(self):
        """J: на экране только создание резерва — текст ведёт к команде восстановления."""
        self.assertIn(dbguard.buildinfo.program_hint("rt.py", "db-restore РЕЗЕРВ.sqlite3"), dbguard.DAMAGED_TEXT)
        self.assertNotIn("экран «Резерв состояния»", dbguard.DAMAGED_TEXT)
        # S264-3 (решение владельца 29.11.2026, «Честный текст»): кнопка резерва здесь не работает — сказано прямо
        self.assertIn("«Создать резерв»", dbguard.DAMAGED_TEXT)
        self.assertIn("не создаётся", dbguard.DAMAGED_TEXT)
        self.assertIn("скопируйте папку данных целиком", dbguard.DAMAGED_TEXT)


if __name__ == "__main__":
    unittest.main()
