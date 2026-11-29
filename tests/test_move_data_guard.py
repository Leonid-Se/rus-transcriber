"""tools/move_data.py (БД-1б): отказ до любых изменений, если в источнике или назначении есть база SQLite.

Данные синтетические, всё во временной папке; настоящая папка данных и окружение пользователя не используются:
APPDATA, LOCALAPPDATA и USERPROFILE подменены на пустую временную папку, чтобы стандартные источники не нашлись.
"""
import contextlib
import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))
import move_data  # noqa: E402


class MoveDataGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = {"APPDATA": str(self.home / "r"), "LOCALAPPDATA": str(self.home / "l"),
               "USERPROFILE": str(self.home)}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.src = self.tmp / "src"
        self.dest = self.tmp / "dest"
        self.src.mkdir()

    def run_tool(self, *extra):
        argv = ["move_data.py", "--src", str(self.src), "--dest", str(self.dest), *extra]
        out = io.StringIO()
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
            try:
                move_data.main()
                return None, out.getvalue()
            except SystemExit as ex:
                return ex.code, out.getvalue()

    def snapshot(self):
        return sorted((str(p.relative_to(self.tmp)), p.stat().st_size if p.is_file() else -1)
                      for p in self.tmp.rglob("*") if "home" not in p.relative_to(self.tmp).parts)

    def test_plain_folder_without_database_is_still_moved(self):
        (self.src / "note.txt").write_text("синтетика", encoding="utf-8")
        code, _out = self.run_tool("--keep-source")
        self.assertIsNone(code)
        self.assertEqual((self.dest / "note.txt").read_text(encoding="utf-8"), "синтетика")

    def test_source_with_state_database_set_is_refused_before_any_change(self):
        for number, name in enumerate(("state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm", "state.sqlite3-journal",
                     "state.sqlite3.incomplete-" + "a" * 32, "state.sqlite3.before-restore-20260101-000000",
                     "STATE.SQLITE3-WAL")):
            with self.subTest(name=name):
                folder = self.tmp / f"src-{number}"
                folder.mkdir()
                (folder / "note.txt").write_text("x", encoding="utf-8")
                (folder / name).write_bytes(b"not really a database")
                self.src = folder
                before = self.snapshot()
                for extra in ((), ("--dry-run",)):
                    code, _out = self.run_tool(*extra)
                    self.assertIsInstance(code, str, extra)
                    self.assertIn("Отказ", code)
                    self.assertIn(name, code)
                self.assertEqual(self.snapshot(), before)           # ничего не создано и не переименовано
                self.assertFalse(self.dest.exists())

    def test_database_in_a_subfolder_and_unusual_name_is_found_by_header(self):
        sub = self.src / "db-backups"
        sub.mkdir()
        con = sqlite3.connect(sub / "copy.bin")                 # имя обычное: признак — заголовок файла
        con.execute("CREATE TABLE t(x)")
        con.commit()
        con.close()
        code, _out = self.run_tool()
        self.assertIsInstance(code, str)
        self.assertIn("заголовок SQLite", code)
        self.assertFalse(self.dest.exists())

    def test_backup_names_without_state_prefix_are_refused(self):
        for name in ("state-before-hypotheses-20260101.sqlite3", "bench_runs.sqlite3", "x.sqlite3-wal"):
            with self.subTest(name=name):
                folder = self.tmp / ("b-" + name)
                folder.mkdir()
                (folder / name).write_bytes(b"")
                self.src = folder
                code, _out = self.run_tool()
                self.assertIsInstance(code, str)
                self.assertIn(name, code)

    def test_destination_with_database_is_refused(self):
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        self.dest.mkdir()
        (self.dest / "state.sqlite3").write_bytes(b"live")
        before = self.snapshot()
        code, _out = self.run_tool()
        self.assertIsInstance(code, str)
        self.assertIn("назначение", code)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.dest / "state.sqlite3").read_bytes(), b"live")
        self.assertFalse((self.dest / "migration.log").exists())

    def test_refusal_does_not_delete_or_rename_the_database(self):
        db = self.src / "state.sqlite3"
        db.write_bytes(b"live")
        self.run_tool()
        self.assertEqual(db.read_bytes(), b"live")
        self.assertEqual([p.name for p in self.tmp.glob("src*")], ["src"])         # не переименована в .moved-*

    def test_link_git_and_nested_folders_are_refused_before_any_change(self):
        """T262-3: ссылка/junction внутри источника, рабочая копия Git, вложенность источника и назначения."""
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "foreign.txt").write_text("чужая папка", encoding="utf-8")
        link = self.src / "link"
        if not make_folder_link(link, outside):
            self.skipTest("ссылку или junction создать не удалось")
        before = self.snapshot()
        code, _out = self.run_tool()
        self.assertIsInstance(code, str)
        self.assertIn("ссылка или junction", code)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((outside / "foreign.txt").read_text(encoding="utf-8"), "чужая папка")

    def test_working_copy_with_git_is_refused(self):
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        (self.src / ".git").mkdir()
        code, _out = self.run_tool("--dry-run")
        self.assertIsInstance(code, str)
        self.assertIn("рабочая копия Git", code)
        self.assertFalse(self.dest.exists())

    def test_nested_source_and_destination_are_refused(self):
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        for dest in (self.src / "inside", self.tmp):                     # назначение в источнике и источник в назначении
            with self.subTest(dest=str(dest)):
                self.dest = dest
                before = self.snapshot()
                code, _out = self.run_tool()
                self.assertIsInstance(code, str)
                self.assertIn("вложены", code)
                self.assertEqual(self.snapshot(), before)


    def test_destination_behind_a_link_into_the_source_is_refused(self):
        """T274-4: вложенность видна и тогда, когда назначение лежит за junction/ссылкой на источник."""
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        link = self.tmp / "via-link"
        if not make_folder_link(link, self.src):
            self.skipTest("ссылку или junction создать не удалось")
        self.dest = link / "inside"
        before = self.snapshot()
        code, _out = self.run_tool()
        self.assertIsInstance(code, str)
        self.assertIn("вложены", code)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.src / "inside").exists())


def make_folder_link(link, target):
    """Папка-ссылка: junction на Windows (права не нужны), иначе символическая ссылка. False — не получилось."""
    try:
        if os.name == "nt":
            done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
            return done.returncode == 0
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        return False


POWERSHELL = shutil.which("powershell")        # Windows PowerShell 5.1 (powershell.exe); pwsh 7 — другой файл


@unittest.skipUnless(POWERSHELL and os.name == "nt", "для проверки move_data.ps1 нужен Windows PowerShell")
class MoveDataPowerShellGuardTests(unittest.TestCase):
    """tools/move_data.ps1 — тот же отказ, что у move_data.py: до любых изменений, в том числе с -DryRun."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        home = self.tmp / "home"
        (home / "l").mkdir(parents=True)
        (home / "r").mkdir()
        self.env = dict(os.environ, APPDATA=str(home / "r"), LOCALAPPDATA=str(home / "l"), USERPROFILE=str(home))
        # Окружение CI запускает тесты из PowerShell 7: его PSModulePath ломает автозагрузку модулей у Windows
        # PowerShell 5.1 (Get-FileHash «не найден»). Своё окружение 5.1 строит сам.
        for key in [key for key in self.env if key.lower() == "psmodulepath"]:      # на Windows ключи — ЗАГЛАВНЫМИ
            del self.env[key]
        self.src = self.tmp / "src"
        self.dest = self.tmp / "dest"
        self.src.mkdir()
        self.script = TOOLS / "move_data.ps1"

    def run_script(self, *extra):
        command = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                   str(self.script), "-Src", str(self.src), "-Dest", str(self.dest), *extra]
        return subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=self.env, cwd=str(self.tmp), timeout=120)

    def run_script_utf8(self, *extra):
        """Как run_script, но консоль 5.1 переведена в UTF-8: причину отказа можно проверить по русскому тексту."""
        quote = lambda value: "'" + str(value).replace("'", "''") + "'"
        command = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; & " + quote(self.script)
                   + " -Src " + quote(self.src) + " -Dest " + quote(self.dest) + "".join(" " + e for e in extra))
        return subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-Command", command], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=self.env, cwd=str(self.tmp), timeout=120)

    def tree(self):
        return sorted(str(p.relative_to(self.tmp)) for p in self.tmp.rglob("*")
                      if "home" not in p.relative_to(self.tmp).parts)

    def test_script_keeps_bom_and_lf(self):
        raw = self.script.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r", raw)

    def test_plain_folder_is_still_moved(self):
        (self.src / "note.txt").write_text("синтетика", encoding="utf-8")
        result = self.run_script("-KeepSource")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.dest / "note.txt").read_text(encoding="utf-8"), "синтетика")

    def test_dry_run_on_plain_folder_creates_nothing(self):
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        before = self.tree()
        result = self.run_script("-DryRun")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.tree(), before)

    def test_source_with_database_set_is_refused_before_any_change(self):
        for number, name in enumerate(("state.sqlite3", "state.sqlite3-wal", "STATE.SQLITE3-SHM",
                                       "state.sqlite3.before-restore-20260101-000000",
                                       "state-before-hypotheses-20260101.sqlite3")):
            with self.subTest(name=name):
                folder = self.tmp / f"src-{number}"
                folder.mkdir()
                (folder / name).write_bytes(b"not really a database")
                self.src = folder
                before = self.tree()
                for extra in ((), ("-DryRun",)):
                    result = self.run_script(*extra)
                    self.assertNotEqual(result.returncode, 0, extra)
                    # консоль PowerShell 5.1 отдаёт кириллицу в OEM-кодировке: по тексту проверяем только «SQLite»
                    self.assertIn("SQLite", result.stdout + result.stderr)
                    self.assertEqual(self.tree(), before)
                self.assertFalse(self.dest.exists())

    def test_link_git_and_nested_folders_are_refused_before_any_change(self):
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "foreign.txt").write_text("чужая папка", encoding="utf-8")
        if not make_folder_link(self.src / "link", outside):
            self.skipTest("ссылку или junction создать не удалось")
        before = self.tree()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("junction", result.stdout + result.stderr)
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.dest.exists())
        self.assertEqual((outside / "foreign.txt").read_text(encoding="utf-8"), "чужая папка")
        os.rmdir(self.src / "link")                         # убрать junction, не трогая содержимое цели
        (self.src / ".git").mkdir()                          # рабочая копия Git
        result = self.run_script("-DryRun")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Git", result.stdout + result.stderr)
        self.assertFalse(self.dest.exists())
        (self.src / ".git").rmdir()
        for dest in (self.src / "inside", self.tmp):         # вложенность в обе стороны
            self.dest = dest
            before = self.tree()
            result = self.run_script()
            self.assertNotEqual(result.returncode, 0, str(dest))
            self.assertEqual(self.tree(), before)

    def test_destination_behind_a_link_into_the_source_is_refused(self):
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        link = self.tmp / "via-link"
        if not make_folder_link(link, self.src):
            self.skipTest("ссылку или junction создать не удалось")
        self.dest = link / "inside"
        before = self.tree()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.tree(), before)
        self.assertFalse((self.src / "inside").exists())
        self.assertFalse((self.src / "note.txt.moved").exists())
        # T274b-4: отказ именно из-за вложенности через ссылку, а не из-за другой ошибки
        result = self.run_script_utf8("-DryRun")
        self.assertNotEqual(result.returncode, 0)
        # консоль PowerShell переносит длинные строки по ширине окна (в CI и локально по-разному): сравниваем без пробелов и переносов
        self.assertIn("вложеныдругвдруга", "".join((result.stdout + result.stderr).split()))
        self.assertEqual(self.tree(), before)

    def test_destination_behind_a_link_with_unavailable_target_is_refused_with_reason(self):
        """T274b-4: junction в пути назначения ведёт в несуществующую папку — отказ с её именем, а не «обычный путь»."""
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        gone = self.tmp / "gone"
        gone.mkdir()
        link = self.tmp / "broken-link"
        if not make_folder_link(link, gone):
            self.skipTest("ссылку или junction создать не удалось")
        self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))     # сама ссылка, до уборки папки
        gone.rmdir()                                      # цель исчезла: Test-Path по ссылке даёт «нет такого пути»
        self.dest = link / "inside"
        before = self.tree()
        for extra in ((), ("-DryRun",)):
            result = self.run_script_utf8(*extra)
            out = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, extra)
            self.assertIn("недоступный путь", out, extra)
            self.assertIn("broken-link", out, extra)
            self.assertEqual(self.tree(), before)
        self.assertFalse(gone.exists())
        self.assertEqual((self.src / "note.txt").read_text(encoding="utf-8"), "x")

    def test_database_header_and_destination_are_checked(self):
        con = sqlite3.connect(self.src / "copy.bin")
        con.execute("CREATE TABLE t(x)")
        con.commit()
        con.close()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SQLite", result.stdout + result.stderr)
        self.assertFalse(self.dest.exists())
        (self.src / "copy.bin").unlink()
        (self.src / "note.txt").write_text("x", encoding="utf-8")
        self.dest.mkdir()
        (self.dest / "state.sqlite3").write_bytes(b"live")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.dest / "state.sqlite3").read_bytes(), b"live")
        self.assertFalse((self.dest / "note.txt").exists())


if __name__ == "__main__":
    unittest.main()
