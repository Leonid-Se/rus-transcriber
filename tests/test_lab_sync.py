"""Сверка lab/ с общим кодом программы: места, где лаборатория намеренно повторяет правило программы
или опирается на её внутренние имена (аудит синхронизации lab/, 29.11.2026, Л-6 и Л-7), и гонки копирования
базы записей (находки T273-1, T273-3 проверки PR №273).

Установщик папку lab/ не ставит, поэтому в установленной копии (selfcheck.py) набор пропускается (T273-2)."""

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / "lab"
HAVE_LAB = (LAB / "lab_sandbox.py").is_file()
if HAVE_LAB:
    sys.path.insert(0, str(LAB))
    import lab_sandbox  # noqa: E402  (не импортирует paths: импорт paths создаёт папки)

NO_LAB = "папки lab/ нет (установленная копия): проверки лаборатории пропущены"


def _paths_data_dir(home, explicit):
    """paths.DATA_DIR в отдельном процессе с временной домашней папкой."""
    env = {k: v for k, v in os.environ.items() if k != "RUS_TRANSCRIBER_DATA"}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
               TEMP=str(home), TMP=str(home))
    if explicit:
        env["RUS_TRANSCRIBER_DATA"] = str(explicit)
    out = subprocess.run([sys.executable, "-B", "-c", "import json, paths; print(json.dumps(str(paths.DATA_DIR)))"],
                         cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    if out.returncode:
        raise AssertionError(out.stderr)
    return Path(json.loads(out.stdout.strip().splitlines()[-1]))


@unittest.skipUnless(HAVE_LAB, NO_LAB)
class DataDirParityTest(unittest.TestCase):
    """Л-6: lab_sandbox.default_data_dirs повторяет paths._data_dir; разойдутся — защита рабочих данных ослабнет."""

    def check(self, explicit):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            target = Path(tmp) / "explicit-data" if explicit else None
            actual = _paths_data_dir(home, target)
            env = {"RUS_TRANSCRIBER_DATA": str(target)} if target else {}
            old = os.environ.get("HOME"), os.environ.get("USERPROFILE")
            os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
            try:
                listed = lab_sandbox.default_data_dirs(env)
            finally:
                for key, value in zip(("HOME", "USERPROFILE"), old):
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            self.assertIn(lab_sandbox._key(lab_sandbox.real(actual)),
                          [lab_sandbox._key(lab_sandbox.real(p)) for p in listed],
                          "место данных paths.py не в списке default_data_dirs лаборатории")

    def test_default_place(self):
        self.check(explicit=False)

    def test_explicit_variable(self):
        self.check(explicit=True)


@unittest.skipUnless(HAVE_LAB, NO_LAB)
class InternalNamesTest(unittest.TestCase):
    """Л-7: внутренние имена программы, на которые опирается лаборатория. Падение — сигнал поправить lab/."""

    USED = {"words": ["_ops", "SAME", "norm_word", "combine_hypotheses", "third_text", "mark_alt"],
            "hypstore": ["_run_files"],
            "storage": ["open_snapshot_readonly"],
            "worker": ["_third_same_model"]}

    # Именованное исключение (решение Архитектора разработки, 29.11.2026): lab_sandbox._open_source_immutable
    # открывает базу-источник только immutable=1 через два внутренних имени storage, потому что открытой
    # функции снимка без побочных файлов пока нет (open_snapshot_readonly при -wal/-shm рядом выбирает mode=ro
    # и меняет -shm рядом с оригиналом — находка T273-1). Задача: «открытая функция снимка в №275»
    # (denII-sudo/rus-transcriber, линия БД, db2); после неё лаборатория заменит вызов отдельным малым PR
    # и уберёт это исключение.
    TEMPORARY_STORAGE = {"_connect": "соединение SQLite с режимом ro&immutable=1 без повторной проверки -wal/-shm",
                         "_readonly_store": "штатная проверка схемы и query_only для этого соединения"}

    def test_temporary_storage_exception(self):
        """Исключение названо явно и действует только для этих двух имён и одного места в lab/."""
        import re
        text = (LAB / "lab_sandbox.py").read_text(encoding="utf-8")
        used = set(re.findall(r"storage\.(_[a-z_]+)\(", text))
        self.assertEqual(used, set(self.TEMPORARY_STORAGE), "внутренние вызовы storage в lab_sandbox.py")
        self.assertIn("временно, до открытой функции storage (№275)", text)
        for path in LAB.glob("*.py"):
            if path.name != "lab_sandbox.py":
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"storage\"?\)?\._[a-z]",
                                    f"{path.name}: внутренние имена storage вне исключения")
        self.test_names_exist(extra={"storage": list(self.TEMPORARY_STORAGE)})

    def test_names_exist(self, extra=None):
        import ast
        used = {k: list(v) for k, v in self.USED.items()}
        for module, names in (extra or {}).items():
            used.setdefault(module, []).extend(names)
        for module, names in used.items():
            tree = ast.parse((ROOT / f"{module}.py").read_text(encoding="utf-8"))
            defined = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
            defined |= {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
                        if isinstance(t, ast.Name)}
            for name in names:
                self.assertIn(name, defined, f"{module}.{name} нет: lab/ на него опирается")


def _folder_hashes(folder):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


@unittest.skipUnless(HAVE_LAB, NO_LAB)
class CopyRacesTest(unittest.TestCase):
    """Гонки copy_database с писателем программы; синтетическая база во временной папке."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.storage = lab_sandbox._import_repo_module("storage")
        self.src = base / "data" / "state.sqlite3"
        self.src.parent.mkdir()
        self.storage.initialize(self.src).close()
        self.dest, self.staging = base / "copy.sqlite3", base / "staging"
        self.writers = []

    def tearDown(self):
        for w in self.writers:
            w.close()
        self.tmp.cleanup()

    def write_late(self, value):
        w = self.storage.open_store(self.src)
        self.writers.append(w)
        w.db.executescript(f"CREATE TABLE lab_late(x); INSERT INTO lab_late VALUES ('{value}');")

    def copy_has_late(self):
        store = self.storage.open_snapshot_readonly(self.dest)
        try:
            return store.db.execute("SELECT x FROM lab_late").fetchone()[0]
        finally:
            store.close()

    def test_journal_appearing_before_open_leaves_source_untouched(self):
        """T273-1: служебные файлы появились после проверки copy_database — рядом с источником ничего не меняется."""
        self.write_late("журнал")                      # писатель держит базу: есть -wal и -shm
        before = _folder_hashes(self.src.parent)
        real, calls = lab_sandbox._side_files, []

        def first_misses(db):                          # первая проверка «опоздала»: журнала ещё не видит
            calls.append(db)
            return [] if len(calls) == 1 else real(db)
        with mock.patch.object(lab_sandbox, "_side_files", first_misses):
            _, method = lab_sandbox.copy_database(self.src, self.dest, self.staging)
        self.assertEqual(_folder_hashes(self.src.parent), before, "папка источника не изменилась (и -shm тоже)")
        self.assertEqual(method, "bytes")
        self.assertEqual(self.copy_has_late(), "журнал")

    def test_wal_appearing_during_byte_copy_is_reread(self):
        """T273-3: -wal появился сразу после проверки при побайтовом чтении — копия перечитана и полна."""
        real_is_file, done = pathlib.Path.is_file, []

        def is_file(path):
            found = real_is_file(path)
            if path.name == "state.sqlite3-wal" and not done:
                done.append(path)
                self.write_late("поздняя")
            return found
        with mock.patch.object(lab_sandbox, "_side_files", lambda db: [db]), \
                mock.patch.object(pathlib.Path, "is_file", is_file):
            _, method = lab_sandbox.copy_database(self.src, self.dest, self.staging)
        self.assertTrue(done, "гонка разыграна")
        self.assertEqual(method, "bytes")
        self.assertEqual(self.copy_has_late(), "поздняя")

    def late_rows(self, store):
        return [r[0] for r in store.db.execute("SELECT x FROM lab_late ORDER BY rowid")]

    def test_a_immutable_misses_nonempty_wal_and_copy_rereads(self):
        """Пункт a: immutable=1 не видит содержимое непустого -wal; copy_database возвращает его побайтным путём."""
        self.write_late("в журнале")
        self.assertGreater(self.src.with_name(self.src.name + "-wal").stat().st_size, 0)
        store = lab_sandbox._open_source_immutable(self.storage, self.src)
        try:
            names = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master")}
        finally:
            store.close()
        self.assertNotIn("lab_late", names, "immutable=1 читает только основной файл: журнал теряется")
        _, method = lab_sandbox.copy_database(self.src, self.dest, self.staging)
        self.assertEqual(method, "bytes")
        self.assertEqual(self.copy_has_late(), "в журнале")

    def test_a_wal_written_during_immutable_backup_is_recopied(self):
        """Пункт a: писатель подтвердил запись в -wal, пока шла копия immutable — копия переделана и полна."""
        real_open = lab_sandbox._open_source_immutable

        def open_then_write(storage, path):
            store = real_open(storage, path)
            self.write_late("во время копии")
            return store
        with mock.patch.object(lab_sandbox, "_open_source_immutable", open_then_write):
            _, method = lab_sandbox.copy_database(self.src, self.dest, self.staging)
        self.assertEqual(method, "bytes")
        self.assertEqual(self.copy_has_late(), "во время копии")

    def test_b_nonempty_wal_copy_is_complete(self):
        """Пункт b: при непустом -wal (много страниц) копия содержит все подтверждённые строки."""
        self.write_late("0")
        w = self.writers[0]
        w.db.executemany("INSERT INTO lab_late VALUES (?)", [(str(i) + "x" * 500,) for i in range(1, 3000)])
        w.db.commit()
        expected = [r[0] for r in w.db.execute("SELECT x FROM lab_late ORDER BY rowid")]
        self.assertGreater(self.src.with_name(self.src.name + "-wal").stat().st_size, 1_000_000)
        _, method = lab_sandbox.copy_database(self.src, self.dest, self.staging)
        self.assertEqual(method, "bytes")
        store = self.storage.open_snapshot_readonly(self.dest)
        try:
            self.assertEqual(self.late_rows(store), expected)
            self.assertEqual(store.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            store.close()

    def test_b_constant_writer_is_refused_not_silently_partial(self):
        """Пункт b: писатель меняет журнал на каждом чтении — отказ с просьбой закрыть программу, копии нет."""
        self.write_late("0")
        w, real_read, n = self.writers[0], lab_sandbox._read_stable, []

        def read_then_write(path, *a, **k):
            out = real_read(path, *a, **k)
            if path.name.endswith("-wal"):
                n.append(1)
                w.db.execute("INSERT INTO lab_late VALUES (?)", (str(len(n)),))
                w.db.commit()
            return out
        with mock.patch.object(lab_sandbox, "_read_stable", read_then_write), \
                mock.patch.object(lab_sandbox.time, "sleep", lambda s: None):
            with self.assertRaises(lab_sandbox.SandboxError):
                lab_sandbox.copy_database(self.src, self.dest, self.staging)
        self.assertFalse(self.dest.exists(), "неполной копии нет")
        self.assertFalse(self.staging.exists())

    def rewrite_same_size(self, path, offset):
        """Перезапись части файла на месте: размер тот же, время изменения возвращено прежним (так ведёт себя
        -wal, который SQLite после checkpoint пишет с начала, когда время на Windows не сдвинулось)."""
        st = path.stat()
        with open(path, "r+b") as f:
            f.seek(offset)
            old = f.read(64)
            f.seek(offset)
            f.write(bytes(b ^ 0xFF for b in old))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns), (st.st_size, st.st_mtime_ns))

    def stage_with_rewrite(self, victim, offset):
        real_read, reads = lab_sandbox._read_stable, []

        def read_then_rewrite(path, *a, **k):
            out = real_read(path, *a, **k)
            reads.append(path.name)
            if path.name == victim.name and reads.count(victim.name) == 1:
                self.rewrite_same_size(victim, offset)
            return out
        with mock.patch.object(lab_sandbox, "_read_stable", read_then_rewrite):
            staged = lab_sandbox.stage_database(self.src, self.staging)
        return staged, reads

    def test_c_wal_rewritten_same_size_is_reread(self):
        """Перезапись -wal того же размера и времени во время копии — копия перечитана, журнал в ней текущий."""
        self.write_late("0")
        wal = self.src.with_name(self.src.name + "-wal")
        staged, reads = self.stage_with_rewrite(wal, 64)
        self.assertGreaterEqual(reads.count(wal.name), 2, "журнал перечитан")
        self.assertEqual(staged.with_name(staged.name + "-wal").read_bytes(), wal.read_bytes())
        self.assertEqual(staged.read_bytes(), self.src.read_bytes())

    def test_c_db_rewritten_same_size_during_immutable_copy_is_redone(self):
        """T273b-1: во время копии immutable базу переписали с прежними размером и временем (запись, перенос из
        -wal, закрытие) — снимок не принимается, копия делается заново побайтно и совпадает с текущей базой."""
        real_open = lab_sandbox._open_source_immutable

        def open_then_rewrite(storage, path):
            store = real_open(storage, path)
            st = self.src.stat()
            with open(self.src, "r+b") as f:       # application_id в заголовке: другие байты, база цела
                f.seek(68)
                f.write((0x4C414231).to_bytes(4, "big"))
            os.utime(self.src, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual((self.src.stat().st_size, self.src.stat().st_mtime_ns), (st.st_size, st.st_mtime_ns))
            return store
        with mock.patch.object(lab_sandbox, "_open_source_immutable", open_then_rewrite):
            _, method = lab_sandbox.copy_database(self.src, self.dest, self.staging)
        self.assertEqual(method, "bytes", "снимок с изменившимся содержимым не принят")
        self.assertFalse(self.staging.exists())
        store = self.storage.open_snapshot_readonly(self.dest)
        try:
            self.assertEqual(store.db.execute("PRAGMA application_id").fetchone()[0], 0x4C414231)
        finally:
            store.close()

    def test_c_db_rewritten_same_size_is_reread(self):
        """Перезапись базы того же размера и времени во время копии — копия перечитана и совпадает с файлом."""
        staged, reads = self.stage_with_rewrite(self.src, 2048)
        self.assertGreaterEqual(reads.count(self.src.name), 2, "база перечитана")
        self.assertEqual(staged.read_bytes(), self.src.read_bytes())


if __name__ == "__main__":
    unittest.main()
