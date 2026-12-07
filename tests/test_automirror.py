"""В-2: копия самой свежей проверенной автокопии на другом диске (automirror), решение владельца 28.11.2026.

Только синтетика во временной папке. «Другой диск» здесь — другая временная папка того же тома: проверяется и
предупреждение «копия не независима». Часы и пояс подменяются, как в test_autobackup.
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-automirror-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:                       # данные программы — во временную папку до любого импорта
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import autobackup  # noqa: E402
import automirror  # noqa: E402
import cloudpaths  # noqa: E402
import dbguard  # noqa: E402
import paths  # noqa: E402
import settings  # noqa: E402
import storage  # noqa: E402

TZ = timezone(timedelta(hours=3))


def local(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def join_threads(name):
    for thread in threading.enumerate():
        if thread.name == name:
            thread.join(30)


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="data-", dir=_TMP))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.other = Path(tempfile.mkdtemp(prefix="other-disk-", dir=_TMP))
        self.addCleanup(shutil.rmtree, self.other, ignore_errors=True)
        self.main = self.base / "state.sqlite3"
        patcher = mock.patch.object(paths, "STATE_DB", self.main)
        patcher.start()
        self.addCleanup(patcher.stop)
        dbguard._forget_all()
        self.addCleanup(dbguard._forget_all)
        storage.initialize(self.main, initial_display_name="Тест").close()
        self.folder = autobackup.Folder(self.main)
        self.mirror = self.other / automirror.SUBFOLDER
        self.config = {"db_backup_auto": True, "db_backup_max_gb": 1.0, "db_backup_mirror_dir": str(self.other)}
        self.users = 0

    def write(self, moment):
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

    def run_mirror(self, moment):
        self.assertTrue(self.folder.try_lock())
        try:
            return automirror.run(self.folder, self.config, moment, TZ)
        finally:
            self.folder.unlock()

    def auto_manifest(self):
        return json.loads(self.folder.manifest_path.read_text(encoding="utf-8"))

    def mirror_manifest(self):
        return json.loads((self.mirror / "manifest.json").read_text(encoding="utf-8"))

    def mirror_status(self):
        return self.folder.load_status().get("mirror", {})

    def lines(self, moment=None):
        return autobackup.status_view(now=moment, tz=TZ)["lines"]

    def test_off_by_default_and_without_setting(self):
        self.assertEqual(settings.DEFAULTS["db_backup_mirror_dir"], "")
        self.write(local(date(2030, 3, 4), 10, 0))
        result = self.launch(local(date(2030, 3, 4), 12, 0), db_backup_mirror_dir="")
        self.assertEqual(result["state"], "added")
        self.assertNotIn("mirror", result)
        self.assertEqual(list(self.other.iterdir()), [])
        self.assertNotIn("mirror", self.folder.load_status())

    def test_newest_verified_copy_goes_to_the_other_disk(self):
        self.write(local(date(2030, 3, 4), 10, 0))
        result = self.launch(local(date(2030, 3, 4), 12, 0))
        self.assertEqual((result["state"], result["mirror"]), ("added", "added"))
        source = self.auto_manifest()["copies"][0]
        copy = self.mirror / source["name"]
        self.assertEqual(storage._file_sha256(copy), source["sha256"])
        manifest = self.mirror_manifest()
        self.assertEqual(manifest["owner"], self.auto_manifest()["mirror_owner"])
        self.assertEqual([(c["name"], c["sha256"]) for c in manifest["copies"]], [(source["name"], source["sha256"])])
        self.assertFalse([p for p in self.mirror.iterdir() if ".incomplete-" in p.name])
        self.assertIn("last_success", self.mirror_status())
        self.assertEqual(self.launch(local(date(2030, 3, 4), 15, 0))["mirror"], "current")

    def test_held_staging_on_the_other_disk_is_not_a_failure(self):
        """Б29-1: копия на другом диске опубликована, временное имя не удалилось (держит другая программа) — копия
        удалась; второе имя убирает следующий проход."""
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if autobackup.INCOMPLETE_RE.match(path.name):
                raise PermissionError(32, "держит другая программа")
            return real(path, *args, **kwargs)
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        with mock.patch.object(Path, "unlink", unlink):
            result = self.launch(local(monday, 12, 0))
        self.assertEqual((result["state"], result["mirror"]), ("added", "added"), result)
        self.assertEqual(len([p for p in self.mirror.iterdir() if autobackup.INCOMPLETE_RE.match(p.name)]), 1)
        self.launch(local(monday + timedelta(days=1), 12, 0))
        self.assertFalse([p for p in self.mirror.iterdir() if autobackup.INCOMPLETE_RE.match(p.name)])
        self.assertFalse([p for p in self.main.parent.joinpath("db-backups", "auto").iterdir()
                          if autobackup.INCOMPLETE_RE.match(p.name)])

    def test_copy_after_restore_of_an_older_copy_is_mirrored(self):
        """p: копия после восстановления не самой свежей копии — самая свежая и на другом диске, прежние целы."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        older = self.base / "older.sqlite3"
        shutil.copyfile(self.main, older)
        self.write(local(monday + timedelta(days=1), 10, 0))
        self.launch(local(monday + timedelta(days=1), 12, 0))
        store = storage.open_store(older)
        try:
            user = store.db.execute("SELECT current_user_id FROM installations").fetchone()[0]
            store.db.execute("UPDATE installations SET active=0")
            store.db.execute("INSERT INTO installations VALUES (?, ?, 1)",
                             ("10000000-0000-4000-8000-000000000004", user))
        finally:
            store.close()
        os.replace(older, self.main)
        result = self.launch(local(monday + timedelta(days=3), 9, 0))
        self.assertEqual((result["state"], result["mirror"]), ("added", "added"), result)
        names = [c["name"] for c in self.mirror_manifest()["copies"]]
        self.assertEqual(names, ["state-2030-03-04.sqlite3", "state-2030-03-05.sqlite3", "state-2030-03-07.sqlite3"])
        self.assertEqual(self.launch(local(monday + timedelta(days=4), 9, 0)).get("mirror"), "current")

    def test_same_volume_is_warned(self):
        self.write(local(date(2030, 3, 4), 10, 0))
        self.launch(local(date(2030, 3, 4), 12, 0))
        self.assertTrue(any("на том же диске" in line for line in self.lines()), self.lines())

    def test_unplugged_disk_is_deferred_then_caught_up(self):
        unplugged = self.other / "внешний"
        self.config["db_backup_mirror_dir"] = str(unplugged)
        self.mirror = unplugged / automirror.SUBFOLDER
        day = date(2030, 3, 4)
        self.write(local(day, 10, 0))
        self.assertEqual(self.launch(local(day, 12, 0))["mirror"], "unavailable")
        for later in (2, 3):
            self.write(local(day + timedelta(days=later - 1), 10, 0))
            self.launch(local(day + timedelta(days=later - 1), 12, 0))
            self.assertFalse([line for line in self.lines(local(day + timedelta(days=later - 1), 12, 0))
                              if "другом диске" in line], "до трёх рабочих дней — без неудачи")
        fourth = local(day + timedelta(days=3), 12, 0)
        self.assertTrue(any("не делается 3 дн." in line for line in self.lines(fourth)), self.lines(fourth))
        self.write(local(day + timedelta(days=3), 10, 0))
        self.launch(fourth)                                            # всё ещё отключён: копия дня в auto есть
        unplugged.mkdir()                                              # подключили позже в тот же день
        result = self.launch(local(day + timedelta(days=3), 15, 0))
        self.assertEqual((result["state"], result["mirror"]), ("done_today", "added"))
        newest = autobackup._newest(self.auto_manifest())
        self.assertEqual([c["sha256"] for c in self.mirror_manifest()["copies"]], [newest["sha256"]],
                         "на другой диск идёт только самая свежая копия")
        self.assertFalse([line for line in self.lines(fourth) if "не делается" in line])

    def test_copy_of_the_same_workday_is_replaced_there_too(self):
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.write(local(monday + timedelta(days=1), 3, 0))           # ещё понедельник
        result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual((result["state"], result["mirror"]), ("replaced", "replaced"))
        source = self.auto_manifest()["copies"][0]
        self.assertEqual([(c["name"], c["sha256"]) for c in self.mirror_manifest()["copies"]],
                         [(source["name"], source["sha256"])])
        self.assertEqual(sorted(p.name for p in self.mirror.iterdir()), ["manifest.json", source["name"]])

    def test_same_rule_thins_the_other_disk_and_keeps_foreign_files(self):
        start = date(2030, 3, 4)
        self.write(local(start, 10, 0))
        self.launch(local(start, 12, 0))
        size = self.auto_manifest()["copies"][0]["size"]
        limit = (size * 5 + size // 2) / autobackup.GIB              # помещается 5 копий
        foreign = {self.other / "мои заметки.txt": b"note", self.other / "state-2030-01-01.sqlite3": b"manual",
                   self.mirror / "notes.txt": b"inside"}
        for path, body in foreign.items():
            path.write_bytes(body)
        for number in range(1, 7):
            day = start + timedelta(days=number)
            self.write(local(day, 10, 0))
            self.launch(local(day, 12, 0), db_backup_max_gb=limit)
        days = [entry["workday"][-2:] for entry in self.mirror_manifest()["copies"]]
        self.assertEqual(days, ["04", "06", "08", "09", "10"], "то же правило И-1а, что в auto")
        self.assertEqual(days, [entry["workday"][-2:] for entry in self.auto_manifest()["copies"]])
        for path, body in foreign.items():
            self.assertEqual(path.read_bytes(), body)

    def test_changed_copy_on_the_other_disk_is_set_aside(self):
        """T266-2 на другом диске: копия там испорчена без смены размера — до удаления она отложена в suspect,
        ничего не удалено, человек предупреждён; auto прореживается как обычно."""
        start = date(2030, 3, 4)
        self.write(local(start, 10, 0))
        self.launch(local(start, 12, 0))
        size = self.auto_manifest()["copies"][0]["size"]
        limit = (size * 5 + size // 2) / autobackup.GIB              # помещается 5 копий
        for number in range(1, 5):
            day = start + timedelta(days=number)
            self.write(local(day, 10, 0))
            self.launch(local(day, 12, 0), db_backup_max_gb=limit)
        names = [entry["name"] for entry in self.mirror_manifest()["copies"]]
        oldest = self.mirror / names[0]
        body = bytearray(oldest.read_bytes())
        body[-1] ^= 0xFF
        oldest.write_bytes(bytes(body))
        day = start + timedelta(days=5)
        self.write(local(day, 10, 0))
        result = self.launch(local(day, 12, 0), db_backup_max_gb=limit)
        self.assertEqual((result["state"], result["mirror"], result["kind"]), ("added", "failed", "changed"))
        mirror = self.mirror_manifest()
        self.assertEqual([entry["name"] for entry in mirror["copies"]], names[1:] + ["state-2030-03-09.sqlite3"])
        self.assertEqual(len(mirror["suspect"]), 1)
        self.assertTrue((self.mirror / "suspect" / mirror["suspect"][0]["name"]).is_file())
        self.assertEqual(len(self.auto_manifest()["copies"]), 5, "auto прорежен как обычно")
        self.assertTrue(any("изменилась" in line for line in self.lines()))

    def test_changed_newest_copy_is_not_called_current(self):
        """T269b-2: последняя копия на другом диске изменилась без смены размера, источник не менялся — зеркало не
        объявляется актуальным: копия отложена в suspect, заново записана проверенная, человек предупреждён."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.assertEqual(self.launch(local(monday, 12, 0))["mirror"], "added")
        source = self.auto_manifest()["copies"][0]
        target = self.mirror / source["name"]
        body = bytearray(target.read_bytes())
        body[-1] ^= 0xFF
        target.write_bytes(bytes(body))
        result = self.launch(local(monday + timedelta(days=1), 12, 0))         # база не менялась
        self.assertEqual((result["state"], result["mirror"], result.get("kind")), ("unchanged", "failed", "changed"))
        mirror = self.mirror_manifest()
        self.assertEqual([entry["name"] for entry in mirror["copies"]], [source["name"]])
        self.assertEqual(autobackup._sha256(target), source["sha256"], "проверенная копия записана заново")
        self.assertEqual([entry["reason"] for entry in mirror["suspect"]], ["changed"])
        self.assertTrue(any("изменилась" in line for line in self.lines()))
        self.assertEqual(self.launch(local(monday + timedelta(days=2), 12, 0))["mirror"], "current")

    def test_crash_while_setting_aside_on_the_other_disk_is_resolved(self):
        """T269b-1: обрыв после переноса изменившейся копии в suspect на другом диске, до описи — следующий запуск
        не останавливается на описи."""
        start = date(2030, 3, 4)
        self.write(local(start, 10, 0))
        self.launch(local(start, 12, 0))
        size = self.auto_manifest()["copies"][0]["size"]
        limit = (size * 5 + size // 2) / autobackup.GIB              # помещается 5 копий
        for number in range(1, 5):
            day = start + timedelta(days=number)
            self.write(local(day, 10, 0))
            self.launch(local(day, 12, 0), db_backup_max_gb=limit)
        names = [entry["name"] for entry in self.mirror_manifest()["copies"]]
        oldest = self.mirror / names[0]
        body = bytearray(oldest.read_bytes())
        body[-1] ^= 0xFF
        oldest.write_bytes(bytes(body))

        class Crash(BaseException):
            pass
        real = os.rename

        def rename_then_crash(source, target):
            real(source, target)
            if Path(target).parent.name == "suspect":
                raise Crash
        day = start + timedelta(days=5)
        self.write(local(day, 10, 0))
        with mock.patch("os.rename", rename_then_crash), self.assertRaises(Crash):
            self.launch(local(day, 12, 0), db_backup_max_gb=limit)
        self.folder.unlock()
        result = self.launch(local(day + timedelta(days=1), 12, 0), db_backup_max_gb=limit)
        self.assertEqual((result["mirror"], result.get("kind")), ("failed", "changed"), "T269c-1: порча не теряется")
        self.assertTrue(any("изменилась" in line for line in self.lines()))
        mirror = self.mirror_manifest()
        self.assertEqual([entry["reason"] for entry in mirror["suspect"]], ["changed"])
        self.assertNotIn(names[0], [entry["name"] for entry in mirror["copies"]])
        self.assertFalse(any("setting_aside" in entry for entry in mirror["copies"]))

    def test_clean_copy_on_the_other_disk_is_not_replaced_by_a_damaged_one(self):
        """T266b-1 на другом диске: копия того же дня с повреждёнными правками не вытесняет чистую и там."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        clean = self.mirror_manifest()["copies"][0]
        self.write(local(monday, 18, 0))
        real = storage.finish_snapshot

        def damaged(*args, **kwargs):
            return {**real(*args, **kwargs), "damaged_copies": [{"scope": "document"}]}
        with mock.patch.object(storage, "finish_snapshot", damaged):
            self.assertEqual(self.launch(local(monday + timedelta(days=1), 9, 0))["mirror"], "replaced")
        copies = self.mirror_manifest()["copies"]
        kept = [entry for entry in copies if entry["sha256"] == clean["sha256"]]
        self.assertEqual(len(kept), 1)
        self.assertNotIn("damaged_copies", kept[0])
        self.assertEqual(autobackup._sha256(self.mirror / kept[0]["name"]), clean["sha256"])
        self.assertTrue(any(entry.get("damaged_copies") for entry in copies))

    def test_same_time_with_other_bytes_is_not_current(self):
        """T269c-2: копия источника заменена (то же время последней записи, другое содержимое) — зеркало с прежней
        копией того же времени не объявляется актуальным: копия переносится."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        store = storage.open_store(self.main)
        try:
            store.db.execute("UPDATE local_users SET display_name='правка' WHERE display_name='u1'")
        finally:
            store.close()
        with mock.patch.object(autobackup, "same_state", return_value=False):
            result = self.launch(local(monday + timedelta(days=1), 12, 0))
        self.assertEqual((result["state"], result["mirror"]), ("replaced", "replaced"), result)
        source = self.auto_manifest()["copies"][-1]
        mirror = self.mirror_manifest()["copies"]
        self.assertEqual(mirror[-1]["sha256"], source["sha256"])
        self.assertEqual(autobackup._sha256(self.mirror / mirror[-1]["name"]), source["sha256"])

    def test_switching_mirror_the_same_day_checks_the_new_one(self):
        """T269c-3: проверка байтов за день привязана к папке: другую папку, выбранную в тот же день, проверяют."""
        other = Path(tempfile.mkdtemp(prefix="other-disk-2-", dir=_TMP))
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0), db_backup_mirror_dir=str(other))       # вторая папка получила копию
        second = other / automirror.SUBFOLDER
        name = json.loads((second / "manifest.json").read_text(encoding="utf-8"))["copies"][0]["name"]
        body = bytearray((second / name).read_bytes())
        body[-1] ^= 0xFF
        (second / name).write_bytes(bytes(body))
        tuesday = monday + timedelta(days=1)
        self.assertEqual(self.launch(local(tuesday, 12, 0))["mirror"], "added")  # первая папка, проверка дня
        result = self.launch(local(tuesday, 13, 0), db_backup_mirror_dir=str(other))
        self.assertEqual((result["mirror"], result.get("kind")), ("failed", "changed"), result)
        theirs = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([entry["reason"] for entry in theirs["suspect"]], ["changed"])

    def test_copy_of_other_size_is_set_aside_and_copied_again(self):
        """T269c-4: свежая копия на другом диске изменила размер — она откладывается, проверенная переносится заново,
        человек предупреждён; копирование не останавливается на описи."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        source = self.auto_manifest()["copies"][0]
        target = self.mirror / source["name"]
        target.write_bytes(target.read_bytes() + b"tail")
        result = self.launch(local(monday + timedelta(days=1), 12, 0))
        self.assertEqual((result["mirror"], result.get("kind")), ("failed", "changed"), result)
        self.assertEqual(autobackup._sha256(target), source["sha256"], "проверенная копия на месте")
        self.assertEqual([entry["reason"] for entry in self.mirror_manifest()["suspect"]], ["changed"])
        self.assertEqual(self.launch(local(monday + timedelta(days=2), 12, 0))["mirror"], "current")

    def test_foreign_subfolder_is_not_touched(self):
        self.mirror.mkdir()
        theirs = {"version": 1, "owner": "f" * 32, "copies": [], "thin_pointer": 1, "thin_done": False,
                  "suspect": []}
        (self.mirror / "manifest.json").write_text(json.dumps(theirs), encoding="utf-8")
        (self.mirror / "state-2030-01-01.sqlite3").write_bytes(b"their copy")
        self.write(local(date(2030, 3, 4), 10, 0))
        result = self.launch(local(date(2030, 3, 4), 12, 0))
        self.assertEqual((result["state"], result["mirror"], result["kind"]), ("added", "failed", "foreign"))
        self.assertEqual(json.loads((self.mirror / "manifest.json").read_text(encoding="utf-8")), theirs)
        self.assertEqual((self.mirror / "state-2030-01-01.sqlite3").read_bytes(), b"their copy")
        self.assertTrue(any("другой папки данных" in line for line in self.lines()))

    def test_changed_source_is_not_copied(self):
        self.write(local(date(2030, 3, 4), 10, 0))
        self.launch(local(date(2030, 3, 4), 12, 0), db_backup_mirror_dir="")
        source = self.folder.path / self.auto_manifest()["copies"][0]["name"]
        body = bytearray(source.read_bytes())
        body[-1] ^= 0xFF                                               # тот же размер, другие байты
        source.write_bytes(bytes(body))
        result = self.launch(local(date(2030, 3, 4), 15, 0))
        self.assertEqual((result["mirror"], result["kind"]), ("failed", "copy"))
        self.assertEqual(sorted(p.name for p in self.mirror.iterdir()), [], "ни копии, ни временного файла")
        self.assertTrue(any("не удалось скопировать" in line for line in self.lines()))

    def test_place_rules(self):
        data = self.base
        with self.assertRaises(automirror.Failure):
            automirror.check_place(str(data / "db-backups"), data)    # внутри папки данных
        (data / "inner").mkdir()
        with self.assertRaises(automirror.Failure):
            automirror.check_place(str(data / "inner"), data)
        with self.assertRaises(automirror.Failure):
            automirror.check_place(str(data.parent), data)            # содержит папку данных
        with self.assertRaises(automirror.Failure):
            automirror.check_place("relative\\folder", data)
        (self.other / "file.txt").write_bytes(b"x")
        with self.assertRaises(automirror.Failure):
            automirror.check_place(str(self.other / "file.txt"), data)
        with self.assertRaises(automirror.Unavailable):
            automirror.check_place(str(self.other / "missing"), data)
        root, warnings = automirror.check_place(str(self.other), data)
        self.assertEqual((root, warnings), (self.other, ["same_volume"]))
        with mock.patch.dict(os.environ, {"OneDrive": str(self.other.parent)}):
            self.assertIn("cloud", automirror.check_place(str(self.other), data)[1])
        cloud = {"kind": cloudpaths.CLOUD, "client": "Яндекс Диск", "basis": "registry"}
        with mock.patch.object(cloudpaths, "classify", return_value=cloud):     # не только OneDrive
            self.assertIn("cloud", automirror.check_place(str(self.other), data)[1])

    def test_screen_sets_checks_and_switches_off(self):
        self.addCleanup(settings.update, db_backup_mirror_dir="")
        self.write(local(date(2030, 3, 4), 10, 0))
        autobackup.start_daily(tz=TZ, background=False, config={**self.config, "db_backup_mirror_dir": ""})
        with self.assertRaises(ValueError):
            automirror.set_dir(str(self.base / "db-backups"))
        with self.assertRaises(ValueError):
            automirror.set_dir(str(self.other / "missing"))
        self.assertEqual(settings.load_config()["db_backup_mirror_dir"], "", "отказ — настройка не записана")
        answer = automirror.set_dir(str(self.other))
        join_threads("automirror")
        self.assertEqual(answer["step"], "started")
        self.assertEqual(settings.load_config()["db_backup_mirror_dir"], str(self.other))
        self.assertTrue(any("том же диске" in line for line in answer["warnings"]))
        self.assertEqual(len(self.mirror_manifest()["copies"]), 1, "копия сразу после выбора папки")
        self.assertEqual(automirror.screen_view()["dir"], str(self.other))
        self.assertEqual(automirror.set_dir("")["step"], "off")
        self.assertEqual(settings.load_config()["db_backup_mirror_dir"], "")
        self.assertNotIn("mirror", self.folder.load_status())
        self.assertTrue((self.mirror / "manifest.json").is_file(), "выключение копии там ничего не удаляет")

    def test_missing_copy_on_the_other_disk_does_not_stop_copying(self):
        """M-a (общий recover): пропала копия на другом диске — копирование идёт, человек видит, какой нет."""
        monday = date(2030, 3, 4)
        for number in range(2):
            self.write(local(monday + timedelta(days=number), 10, 0))
            self.launch(local(monday + timedelta(days=number), 12, 0))
        (self.mirror / "state-2030-03-04.sqlite3").unlink()
        self.write(local(monday + timedelta(days=2), 10, 0))
        moment = local(monday + timedelta(days=2), 12, 0)
        result = self.launch(moment)
        self.assertEqual((result["state"], result["mirror"]), ("added", "added"), result)
        self.assertEqual([c["workday"] for c in self.mirror_manifest()["copies"]], ["2030-03-05", "2030-03-06"])
        self.assertTrue(any("на другом диске: нет на месте копии за 2030-03-04" in line for line in self.lines(moment)),
                        self.lines(moment))
        self.assertTrue(any("на другом диске: нет на месте" in line
                            for line in self.lines(moment + timedelta(days=30))), "X-3: сама строка не гаснет")
        with mock.patch("settings.load_config", return_value=self.config):
            autobackup.answer("forget_missing")
        self.assertFalse(any("нет на месте" in line for line in self.lines(moment)))
        self.assertIn("missing", self.mirror_manifest(), "G-3: ответ не ходит на другой диск (он может быть отключён)")
        self.launch(moment)                                             # следующий шаг туда применяет ответ
        self.assertNotIn("missing", self.mirror_manifest())
        self.assertNotIn("forget_missing", self.mirror_status())
        self.assertFalse(any("нет на месте" in line for line in self.lines(moment)))

    def test_copies_of_the_previous_base_leave_the_rotation_on_the_other_disk_too(self):
        """M-1: после ответа «это новая база» копии прежней базы и на другом диске уходят в previous-*, целые."""
        monday = date(2030, 3, 4)
        for number in range(2):
            self.write(local(monday + timedelta(days=number), 10, 0))
            self.launch(local(monday + timedelta(days=number), 12, 0))
        before = {p.name: storage._file_sha256(p) for p in self.mirror.glob("state-*.sqlite3")}
        self.assertEqual(len(before), 2)
        manifest = self.mirror_manifest()                               # копии там сняты до сверки: store_id — из файла
        for entry in manifest["copies"]:
            del entry["summary"]["store_id"]
        (self.mirror / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.main) + suffix).unlink(missing_ok=True)
        dbguard._forget_all()
        storage.initialize(self.main, initial_display_name="Тест").close()
        self.write(local(monday + timedelta(days=1), 20, 0))
        result = self.launch(local(monday + timedelta(days=2), 12, 0))
        self.assertEqual((result["state"], result.get("kind")), ("failed", "other_base"))
        self.assertEqual({p.name: storage._file_sha256(p) for p in self.mirror.glob("state-*.sqlite3")}, before)
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        result = self.launch(local(monday + timedelta(days=2), 13, 0))
        self.assertEqual((result["state"], result["mirror"]), ("added", "added"), result)
        manifest = self.mirror_manifest()
        self.assertEqual([c["sha256"] for c in manifest["copies"]], [self.auto_manifest()["copies"][0]["sha256"]])
        kept = self.mirror / manifest["previous"][0]["folder"]
        self.assertEqual({p.name: storage._file_sha256(p) for p in kept.iterdir()}, before)

    def test_copies_of_an_unknown_base_on_the_other_disk_are_not_opened_replaced_or_thinned(self):
        """G-7: у копий на другом диске нет store_id и в auto таких копий нет — SQLite там не открывается (вопрос 8),
        копирование останавливается со строкой человеку, файлы целы."""
        monday = date(2030, 3, 4)
        for number in range(2):
            self.write(local(monday + timedelta(days=number), 10, 0))
            self.launch(local(monday + timedelta(days=number), 12, 0))
        before = {p.name: storage._file_sha256(p) for p in self.mirror.iterdir() if p.name.startswith("state-")}
        theirs = self.mirror_manifest()
        for entry in theirs["copies"]:
            del entry["summary"]["store_id"]
        (self.mirror / "manifest.json").write_text(json.dumps(theirs), encoding="utf-8")
        manifest = self.auto_manifest()                                 # в auto этих копий уже нет
        for entry in manifest["copies"]:
            (self.folder.path / entry["name"]).unlink()
        manifest["copies"] = []
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.write(local(monday + timedelta(days=1), 20, 0))
        moment = local(monday + timedelta(days=2), 12, 0)
        with mock.patch.object(storage, "open_snapshot_readonly", wraps=storage.open_snapshot_readonly) as opened:
            result = self.launch(moment)
        self.assertEqual((result["mirror"], result.get("kind")), ("failed", "unknown_base"), result)
        self.assertFalse([call for call in opened.call_args_list if self.mirror in Path(call.args[0]).parents])
        self.assertEqual({p.name: storage._file_sha256(p) for p in self.mirror.iterdir()
                          if p.name.startswith("state-")}, before)
        self.assertTrue(any("от той ли базы копии на другом диске" in line for line in self.lines(moment)))

    def test_source_copy_without_store_id_is_checked_by_its_file(self):
        """T294-2: у исходной автокопии нет store_id в сводке (снята до сверки), а на другом диске копия того же
        рабочего дня — другой базы. store_id исходной читается из её файла в auto: копия другой базы не заменяется и
        не удаляется, а уходит в previous-*. Файл исходной не читается — unknown_base, на другом диске ничего не
        тронуто."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        self.write(local(monday, 18, 0))                                # копия того же дня — новая в auto
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 9, 0), db_backup_mirror_dir="")["state"],
                         "replaced")
        theirs = self.mirror_manifest()
        theirs["copies"][0]["summary"]["store_id"] = "другая-база"
        (self.mirror / "manifest.json").write_text(json.dumps(theirs), encoding="utf-8")
        manifest = self.auto_manifest()
        del manifest["copies"][0]["summary"]["store_id"]
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        before = {p.name: storage._file_sha256(p) for p in self.mirror.iterdir() if p.name.startswith("state-")}
        self.assertEqual(len(before), 1)
        with mock.patch.object(storage, "open_snapshot_readonly", side_effect=OSError("не читается")):
            result = self.launch(local(monday + timedelta(days=1), 10, 0))
            mirror = self.run_mirror(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual(result, {"state": "failed", "kind": "unknown_base"})
        self.assertEqual(mirror, {"mirror": "failed", "kind": "unknown_base"})
        self.assertEqual({p.name: storage._file_sha256(p) for p in self.mirror.iterdir()
                          if p.name.startswith("state-")}, before)
        result = self.launch(local(monday + timedelta(days=1), 11, 0))
        self.assertEqual(result["mirror"], "added", result)
        theirs = self.mirror_manifest()
        kept = self.mirror / theirs["previous"][0]["folder"]
        self.assertEqual({p.name: storage._file_sha256(p) for p in kept.iterdir()}, before,
                         "копия другой базы цела, в своей подпапке")
        self.assertEqual([c["sha256"] for c in theirs["copies"]], [self.auto_manifest()["copies"][0]["sha256"]])

    def test_copy_of_other_size_on_the_other_disk_waits_for_the_base_check(self):
        """T294-8: на другом диске копия другого размера, а база исходной автокопии неизвестна — файл не переносится в
        suspect (unknown_base, всё на месте); база известна — откладывается, как прежде (T269c-4)."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        copy = self.mirror / self.mirror_manifest()["copies"][0]["name"]
        body = copy.read_bytes() + b"tail"
        copy.write_bytes(body)
        manifest = self.auto_manifest()
        del manifest["copies"][0]["summary"]["store_id"]
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with mock.patch.object(storage, "open_snapshot_readonly", side_effect=OSError("не читается")):
            result = self.launch(local(monday, 13, 0))
            mirror = self.run_mirror(local(monday, 13, 0))
        self.assertEqual(result, {"state": "failed", "kind": "unknown_base"})
        self.assertEqual(mirror, {"mirror": "failed", "kind": "unknown_base"})
        self.assertEqual(copy.read_bytes(), body)
        self.assertFalse((self.mirror / "suspect").exists() and list((self.mirror / "suspect").iterdir()))
        result = self.launch(local(monday, 14, 0))
        self.assertEqual((result["mirror"], result.get("kind")), ("failed", "changed"), result)
        suspect = self.mirror_manifest()["suspect"]
        self.assertEqual([entry["reason"] for entry in suspect], ["changed"])
        self.assertEqual((self.mirror / "suspect" / suspect[0]["name"]).read_bytes(), body)

    def test_nothing_is_set_aside_on_the_other_disk_without_a_source_copy(self):
        """T294-11: в папке резервов нет исходной автокопии (сверять базу не с чем), а на другом диске копия другого
        размера — она не переносится в suspect и ничего не удаляется: неизвестная база, строка человеку."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        copy = self.mirror / self.mirror_manifest()["copies"][0]["name"]
        body = copy.read_bytes() + b"tail"
        copy.write_bytes(body)
        manifest = self.auto_manifest()
        for entry in manifest["copies"]:
            (self.folder.path / entry["name"]).unlink()
        manifest["copies"] = []
        self.folder.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        result = self.launch(local(monday, 13, 0))
        self.assertEqual((result["mirror"], result.get("kind")), ("failed", "unknown_base"), result)
        self.assertEqual(copy.read_bytes(), body)
        self.assertFalse((self.mirror / "suspect").exists() and list((self.mirror / "suspect").iterdir()))
        self.assertEqual(len(self.mirror_manifest()["copies"]), 1)
        self.assertTrue(any("нет проверенной копии, с которой сверить" in line for line in self.lines()))

    def mirror_aside(self, store_id):
        """Прежняя копия .replaced-* на другом диске в ожидании удаления (файл — байты нынешней копии там)."""
        theirs = self.mirror_manifest()
        source = self.mirror / theirs["copies"][0]["name"]
        aside = self.mirror / ("state-2030-03-03.sqlite3.replaced-" + "cd" * 16)
        aside.write_bytes(source.read_bytes())
        theirs["aside_pending"] = [{"name": aside.name, "size": aside.stat().st_size,
                                    "sha256": storage._file_sha256(aside), **({"store_id": store_id} if store_id else {})}]
        (self.mirror / "manifest.json").write_text(json.dumps(theirs), encoding="utf-8")
        return aside

    def test_replacement_on_the_other_disk_does_not_open_databases_there(self):
        """O294-2: замена копии дня на другом диске доудаляет прежние .replaced-* без открытия SQLite там (вопрос 8):
        запись без store_id сверяется по той же копии в auto, не нашлась — файл остаётся."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        aside = self.mirror_aside(None)
        self.write(local(monday, 18, 0))
        with mock.patch.object(storage, "open_snapshot_readonly", wraps=storage.open_snapshot_readonly) as opened:
            result = self.launch(local(monday + timedelta(days=1), 9, 0))
        self.assertEqual(result["mirror"], "replaced", result)
        self.assertFalse([call for call in opened.call_args_list if self.mirror in Path(call.args[0]).parents])
        self.assertTrue(aside.exists())

    def test_nothing_is_deleted_on_the_other_disk_in_a_pass_that_found_damage(self):
        """O294-1 (P16): на другом диске нашлась копия другого размера — в этот проход прежние .replaced-* там не
        доудаляются (как в auto при порче)."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        aside = self.mirror_aside(self.auto_manifest()["copies"][0]["summary"]["store_id"])
        copy = self.mirror / self.mirror_manifest()["copies"][0]["name"]
        copy.write_bytes(copy.read_bytes() + b"tail")
        result = self.launch(local(monday, 13, 0))
        self.assertEqual((result["mirror"], result.get("kind")), ("failed", "changed"), result)
        self.assertTrue(aside.exists(), "в проходе с порчей не удалена")
        self.assertEqual(self.launch(local(monday, 14, 0))["mirror"], "current")
        self.assertFalse(aside.exists(), "следующий проход доудалил")

    def test_kept_previous_copy_on_the_other_disk_is_never_deleted(self):
        """T294-15 (другой диск, те же функции): сохраняемая прежняя копия в ожидании удаления — другой базы остаётся,
        своей — обратно копией в ротацию; удаляющий шаг её не удаляет."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        current = self.auto_manifest()["copies"][0]["summary"]["store_id"]
        aside = self.mirror_aside(None)
        mirror = automirror.MirrorFolder(self.other)
        theirs = mirror.load_manifest()
        kept = dict(theirs["copies"][0])
        theirs["aside_pending"][0].update({"keep": True, "kept": kept})
        with mock.patch.object(storage, "open_snapshot_readonly") as opened:
            autobackup._delete_asides(mirror, theirs, current, base_of=lambda item: "другая-база")
            self.assertTrue(aside.exists())
            self.assertEqual([item["name"] for item in theirs["aside_pending"]], [aside.name])
            autobackup._delete_asides(mirror, theirs, current, base_of=lambda item: current)
            opened.assert_not_called()
        self.assertTrue(aside.exists(), "не удалена")
        self.assertEqual(theirs["aside_pending"], [])
        self.assertIn(aside.name, [item["name"] for item in theirs["copies"]])

    def kept_mirror_aside(self, store_id, *, present=True):
        """Сохраняемая (keep) прежняя копия .replaced-* на другом диске в ожидании удаления. -> (папка, опись, файл)."""
        aside = self.mirror_aside(store_id)
        if not present:
            aside.unlink()
        mirror = automirror.MirrorFolder(self.other)
        theirs = mirror.load_manifest()
        theirs["aside_pending"][0].update({"keep": True, "kept": dict(theirs["copies"][0])})
        mirror.save_manifest(theirs)
        return mirror, theirs, aside

    def test_lost_kept_copy_on_the_other_disk_stops_deletions_in_the_same_pass(self):
        """T294-16 (другой диск, те же функции): пропала сохраняемая прежняя копия — в этом же проходе там не удаляются
        ни другие прежние копии .replaced-*, ни вторые имена."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        current = self.auto_manifest()["copies"][0]["summary"]["store_id"]
        mirror, theirs, aside = self.kept_mirror_aside(None, present=False)
        copy = theirs["copies"][0]
        doomed = self.mirror / ("state-2030-03-02.sqlite3.replaced-" + "ef" * 16)
        doomed.write_bytes((self.mirror / copy["name"]).read_bytes())
        twin = self.mirror / (copy["name"] + ".incomplete-" + "12" * 16)
        os.link(self.mirror / copy["name"], twin)
        theirs["aside_pending"].insert(0, {"name": doomed.name, "size": copy["size"], "sha256": copy["sha256"]})
        autobackup.finish_deletions(mirror, theirs, current, base_of=lambda item: current)
        self.assertEqual([item["name"] for item in theirs["unconfirmed_asides"]], [aside.name])
        self.assertTrue(doomed.exists(), "другая прежняя копия в этом проходе не удалена")
        self.assertTrue(twin.exists(), "второе имя в этом проходе не удалено")

    def test_lost_kept_copy_on_the_other_disk_is_not_dropped_when_the_base_changes(self):
        """T294-17 (другой диск, тот же перенос): пропавшая сохраняемая прежняя копия при смене базы — неподтверждённая,
        а не снятая молча; удаления там остановлены."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        mirror, theirs, aside = self.kept_mirror_aside(None, present=False)
        autobackup.retire_copies(mirror, theirs)
        theirs = mirror.load_manifest()
        self.assertEqual([item["name"] for item in theirs["unconfirmed_asides"]], [aside.name])
        self.assertEqual(theirs["aside_pending"], [])
        self.assertTrue(autobackup.deletions_paused(theirs))
        self.assertEqual(automirror._unconfirmed_asides(theirs), [{"workday": "2030-03-03"}])

    def fail_move_after_lost_copy(self, reread=None):
        """На другом диске при смене базы пропавшая сохраняемая копия записана в опись (пауза удалений), затем перенос
        другой копии прежней базы не удался (файл занят). reread — что вернёт (или бросит) каждое следующее чтение описи
        другого диска в этом шаге. -> (результат шага, строки экрана)."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        mirror, theirs, _ = self.kept_mirror_aside(None, present=False)
        theirs["copies"][0]["summary"]["store_id"] = "другая-база"
        mirror.save_manifest(theirs)
        real_rename, real_load, calls = os.rename, automirror.MirrorFolder.load_manifest, []

        def busy(source, target):
            if Path(target).parent.name.startswith("previous-"):
                raise PermissionError("файл занят")
            return real_rename(source, target)

        def load(folder):
            calls.append(folder)
            return reread() if reread is not None and len(calls) > 1 else real_load(folder)
        with mock.patch.object(autobackup.os, "rename", busy),                 mock.patch.object(automirror.MirrorFolder, "load_manifest", load):
            result = self.launch(local(monday, 13, 0))
        self.assertEqual(result["mirror"], "failed", result)
        self.assertTrue(autobackup.deletions_paused(self.mirror_manifest()))
        return result, self.lines()

    def assert_lost_copy_shown(self, lines):
        self.assertTrue(any(line.startswith("Копия резерва на другом диске: прежней копии за 2030-03-03 после "
                                            "прерванной замены нет на месте") for line in lines), lines)

    def test_lost_kept_copy_on_the_other_disk_is_shown_even_if_moving_then_fails(self):
        """T294-19: пропавшая сохраняемая копия записана в опись, затем перенос не удался — человек видит и неудачу, и
        пропавшую копию."""
        self.assert_lost_copy_shown(self.fail_move_after_lost_copy()[1])

    def test_lost_kept_copy_is_shown_even_if_the_other_disk_drops_after_the_failure(self):
        """T294-20: после сбоя опись другого диска уже не читается (диск отключился) — строка о пропавшей копии и паузе
        всё равно на экране: показывается опись, прочитанная в этом проходе."""
        def gone():
            raise OSError("диск отключён")
        self.assert_lost_copy_shown(self.fail_move_after_lost_copy(gone)[1])

    def test_failure_shows_only_the_manifest_checked_in_this_pass(self):
        """T294-21: между сверкой владельца и обработчиком неудачи подпапку подменили чужой — обработчик показывает
        опись, сверенную в этом проходе, а не прочитанную заново чужую."""
        def foreign():
            return {"version": 1, "owner": "чужая", "copies": [], "suspect": [], "aside_pending": [],
                    "unconfirmed_asides": [{"workday": "2030-03-01"}]}
        lines = self.fail_move_after_lost_copy(foreign)[1]
        self.assert_lost_copy_shown(lines)
        self.assertFalse(any("2030-03-01" in line for line in lines), lines)

    def test_written_lost_copy_stays_shown_if_its_return_is_not_saved(self):
        """T294-22: пропавшую сохраняемую копию вернули на место — пометка снята в памяти, но запись описи другого диска
        не удалась. В записанной описи пропажа и пауза удалений остаются — и на экране строка о них не пропадает."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        current = self.auto_manifest()["copies"][0]["summary"]["store_id"]
        mirror, theirs, aside = self.kept_mirror_aside(current)
        body = aside.read_bytes()
        aside.unlink()
        autobackup.finish_deletions(mirror, theirs, current, base_of=lambda item: current)
        self.assertTrue(autobackup.deletions_paused(self.mirror_manifest()))
        aside.write_bytes(body)                   # вернули на место

        def refused(folder, manifest):
            raise OSError("запись описи не удалась")
        with mock.patch.object(automirror.MirrorFolder, "save_manifest", refused):
            result = self.launch(local(monday, 13, 0))
        self.assertEqual(result["mirror"], "failed", result)
        self.assertTrue(autobackup.deletions_paused(self.mirror_manifest()), "в записанной описи пауза осталась")
        self.assert_lost_copy_shown(self.lines())

    def test_foreign_manifest_is_not_shown_after_its_owner_check_fails(self):
        """T294-21: опись подпапки — чужая (владелец не совпал): шаг отказывает, и её сведения на экран не попадают."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        theirs = self.mirror_manifest()
        theirs.update({"owner": "чужая", "unconfirmed_asides": [{"name": "x", "workday": "2030-03-01"}]})
        (self.mirror / "manifest.json").write_text(json.dumps(theirs), encoding="utf-8")
        result = self.launch(local(monday, 13, 0))
        self.assertEqual((result["mirror"], result.get("kind")), ("failed", "foreign"), result)
        self.assertFalse(any("2030-03-01" in line for line in self.lines()), self.lines())

    def test_kept_copy_waiting_on_the_other_disk_is_explained_to_the_person(self):
        """T294-18 (другой диск): сохраняемая прежняя копия другой базы ждёт там — человек видит строку о ней."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        _, _, aside = self.kept_mirror_aside("другая-база")
        self.assertEqual(self.launch(local(monday, 13, 0))["mirror"], "current")
        self.assertTrue(any(line.startswith("Копия резерва на другом диске: сохраняемая прежняя копия за 2030-03-03")
                            for line in self.lines()), self.lines())
        self.assertTrue(aside.exists())

    def test_unconfirmed_move_on_the_other_disk_is_shown_even_if_copying_then_fails(self):
        """T294-10: на другом диске перенос копии прежней базы не подтвердился, а затем не хватило места — человек
        видит и неудачу, и то, что удаления там остановлены."""
        monday = date(2030, 3, 4)
        self.write(local(monday, 10, 0))
        self.launch(local(monday, 12, 0))
        copy = self.mirror / self.mirror_manifest()["copies"][0]["name"]      # изменилась на другом диске (размер
        data = copy.read_bytes()                                        # тот же — до переноса её не откладывают)
        copy.write_bytes(data[:-1] + (b"\1" if data[-1:] == b"\0" else b"\0"))
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.main) + suffix).unlink(missing_ok=True)
        dbguard._forget_all()
        storage.initialize(self.main, initial_display_name="Тест").close()
        self.write(local(monday + timedelta(days=1), 10, 0))
        self.assertEqual(self.launch(local(monday + timedelta(days=1), 12, 0)).get("kind"), "other_base")
        with mock.patch.object(autobackup, "start_daily", return_value={"state": "started"}):
            autobackup.answer("new_base")
        real = shutil.disk_usage

        def full(path):
            if self.other in Path(path).parents or Path(path) == self.other:
                return real(path)._replace(free=0)
            return real(path)
        with mock.patch.object(automirror.shutil, "disk_usage", full):
            result = self.launch(local(monday + timedelta(days=1), 13, 0))
        self.assertEqual((result["state"], result["mirror"], result.get("kind")), ("added", "failed", "space"), result)
        moment = local(monday + timedelta(days=1), 14, 0)
        lines = self.lines(moment)
        self.assertTrue(any("не хватило места" in line for line in lines), lines)
        self.assertTrue(any("не удаляет в этой папке и другие резервы" in line for line in lines), lines)

    def test_question_of_the_other_disk_and_thin_answer(self):
        self.write(local(date(2030, 3, 4), 10, 0))
        self.launch(local(date(2030, 3, 4), 12, 0))
        status = self.folder.load_status()
        status["mirror"]["question"] = {"kind": "limit", "count": 9, "oldest_workday": "2030-03-01",
                                        "limit_gb": 1.0, "needed_gb": 1.2}
        self.folder.save_status(status)
        manifest = self.mirror_manifest()
        manifest["thin_pointer"], manifest["thin_done"] = 5, True
        (self.mirror / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        view = autobackup.status_view()
        self.assertEqual(view["question"]["kind"], "limit")
        self.assertTrue(any("на другом диске достигли предела" in line for line in view["lines"]))
        with mock.patch("settings.load_config", return_value=self.config):
            autobackup.answer("thin")
        self.assertEqual((self.mirror_manifest()["thin_pointer"], self.mirror_manifest()["thin_done"]), (1, False))
        self.assertIsNone(autobackup.status_view()["question"])

    def test_self_check_part(self):
        self.write(local(date(2030, 3, 4), 10, 0))
        self.launch(local(date(2030, 3, 4), 12, 0))
        part = autobackup.self_check_report(tz=TZ)["mirror"]
        self.assertTrue(part["enabled"])
        self.assertIsNotNone(part["last_success"])
        self.assertNotIn(str(self.other), json.dumps(autobackup.self_check_report(tz=TZ), ensure_ascii=False),
                         "в самопроверке нет путей")


if __name__ == "__main__":
    unittest.main()
