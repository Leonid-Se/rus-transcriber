"""БД-8б (а): вопрос до запуска записи в облачной папке, таблица ответов, точные теги Cloud Files в защите пути.

Только синтетика во временной папке: признак облака подменяется (cloudpaths.classify), настоящие облачные папки
не проверяются (Д8-2 — только код: на компьютере с клиентом облака — отдельная проверка владельца). Настоящий
junction создаётся во временной папке (только Windows).
"""
import asyncio
import atexit
import io
import json
import re
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-cloud-dec-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP

import cloud_decisions  # noqa: E402
import cloudpaths  # noqa: E402
import documents  # noqa: E402
import storage  # noqa: E402

CLOUD = {"kind": "cloud", "client": "OneDrive", "basis": "sync_root", "account": "Personal"}
PERSONAL = "OneDrive (личная учётная запись)"


def classify_as(mapping, default=None):
    """Подмена cloudpaths.classify: папка → ответ; прочее — local."""
    def fake(path):
        key = os.path.normcase(str(path))
        for folder, info in mapping.items():
            if key == os.path.normcase(str(folder)):
                return dict(info)
        return dict(default or {"kind": "local", "client": None, "basis": None})
    return mock.patch.object(cloudpaths, "classify", side_effect=fake)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="case-", dir=_TMP))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.db = self.root / "data" / "state.sqlite3"
        self.db.parent.mkdir()
        storage.initialize(self.db).close()
        self.cloud_a = self.root / "OneDrive" / "a"
        self.cloud_b = self.root / "OneDrive" / "b"
        self.other = self.root / "Dropbox" / "c"
        for folder in (self.cloud_a, self.cloud_b, self.other):
            folder.mkdir(parents=True)
            (folder / "rec.wav").write_bytes(b"RIFF")
        cloud_decisions._BACKUP_DONE.clear()

    def store(self):
        store = storage.open_store(self.db)
        self.addCleanup(store.close)
        return store

    def drop_table(self):
        db = sqlite3.connect(self.db)
        try:
            db.execute("DROP TABLE cloud_decisions")
            db.commit()
        finally:
            db.close()

    def clouds(self):
        return classify_as({self.cloud_a: CLOUD, self.cloud_b: CLOUD,
                            self.other: {"kind": "cloud", "client": "Dropbox", "basis": "tag"}})

    @staticmethod
    def key(folder):
        return cloud_decisions.folder_key(Path(folder).resolve())

    def ans(self, scope, how, folder):
        """Ответ человека на вопрос о папке folder (ключ папки — из вопроса)."""
        return {"scope": scope, "how": how, "folder": self.key(folder)}

    def count(self, store):
        return store.db.execute("SELECT COUNT(*) FROM cloud_decisions").fetchone()[0]


class TableTests(Base):
    def test_new_store_has_table_and_schema_stays_4(self):
        store = self.store()
        self.assertTrue(store.has_cloud_decisions())
        self.assertEqual(store.db.execute("SELECT schema_version FROM store_meta").fetchone()[0], 4)
        self.assertIsNone(store.cloud_decision("folder", "x"))

    def test_old_store_without_table_opens_reads_none_and_reader_does_not_write(self):
        self.drop_table()
        store = self.store()
        self.assertFalse(store.has_cloud_decisions())
        self.assertIsNone(store.cloud_decision("client", "onedrive"))
        with self.assertRaises(storage.StorageError):
            store.record_cloud_decision("folder", "x", "OneDrive", "registry", "dialog")
        before = self.db.read_bytes()
        reader = storage.open_store_readonly(self.db)
        try:
            self.assertFalse(reader.has_cloud_decisions())
            self.assertIsNone(reader.cloud_decision("folder", "x"))
        finally:
            reader.close()
        self.assertEqual(self.db.read_bytes(), before)

    def test_old_store_gets_backup_then_empty_table_once(self):
        self.drop_table()
        store = self.store()
        with mock.patch.object(storage.Store, "backup", side_effect=OSError("диск полон")):
            with self.assertRaises(OSError):
                cloud_decisions.ensure_table(store)
        self.assertFalse(store.has_cloud_decisions())             # резерв не удался — таблицы нет
        cloud_decisions.ensure_table(store)
        self.assertTrue(store.has_cloud_decisions())
        backups = sorted((self.db.parent / "db-backups").glob("state-before-cloud-decisions-*.sqlite3"))
        self.assertEqual(len(backups), 1)
        old = storage.open_snapshot_readonly(backups[0])
        try:
            self.assertFalse(old.has_cloud_decisions())           # резерв — база как была до таблицы
        finally:
            old.close()
        cloud_decisions.ensure_table(store)
        self.assertEqual(len(list((self.db.parent / "db-backups").glob("state-before-cloud-decisions-*"))), 1)

    def test_table_created_but_backup_kept_on_retry_after_table_failure(self):
        self.drop_table()
        store = self.store()
        with mock.patch.object(storage.Store, "create_cloud_decisions_table", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                cloud_decisions.ensure_table(store)
        cloud_decisions.ensure_table(store)                        # повтор только создаёт таблицу
        self.assertTrue(store.has_cloud_decisions())
        self.assertEqual(len(list((self.db.parent / "db-backups").glob("state-before-cloud-decisions-*"))), 1)

    def test_only_human_answers_are_stored(self):
        store = self.store()
        for how in ("off", "model", "agent", ""):
            with self.assertRaises(ValueError):
                store.record_cloud_decision("folder", "x", "OneDrive", "registry", how)
        with self.assertRaises(sqlite3.IntegrityError):
            store.db.execute("INSERT INTO cloud_decisions VALUES ('folder', 'y', '', 'no_files', '', 'dialog', 'now')")


class GateTests(Base):
    def test_local_is_ok_without_question(self):
        with classify_as({}):
            self.assertEqual(cloud_decisions.require(self.store(), self.cloud_a / "rec.wav"), ([], None))

    def test_incomplete_check_warns_without_question(self):
        with classify_as({}, {"kind": "unknown", "client": None, "basis": "incomplete"}):
            warnings, allowed = cloud_decisions.require(self.store(), self.cloud_a / "rec.wav")
        self.assertEqual(len(warnings), 1)
        self.assertIn("Не удалось до конца проверить", warnings[0])
        self.assertIsNone(allowed)
        with classify_as({}, {"kind": "unknown", "client": None, "basis": None}), \
                mock.patch.object(cloud_decisions, "_windows", return_value=False):   # не Windows — без шума
            self.assertEqual(cloud_decisions.require(self.store(), self.cloud_a / "rec.wav"), ([], None))

    def test_t276_5_unknown_without_basis_on_windows_warns(self):
        # T276-5: общий сбой детектора (unknown без признака) на Windows не проходит молча
        with classify_as({}, {"kind": "unknown", "client": None, "basis": None}), \
                mock.patch.object(cloud_decisions, "_windows", return_value=True):
            warnings, allowed = cloud_decisions.require(self.store(), self.cloud_a / "rec.wav")
        self.assertEqual(len(warnings), 1)
        self.assertIn("Не удалось до конца проверить", warnings[0])
        self.assertIsNone(allowed)

    @unittest.skipUnless(os.name == "nt", "признаки облака есть только на Windows")
    def test_t276_5_real_detector_partial_and_total_failure_warn(self):
        # настоящий cloudpaths.classify (после №272): сбой одного признака и сбой всего детектора — не «локальная»,
        # а предупреждение в ответе запуска; ничего не записано
        store = self.store()
        plain = self.root / "plain"                  # имя без признака облака: иначе облако «по имени»
        plain.mkdir()
        (plain / "rec.wav").write_bytes(b"RIFF")
        self.addCleanup(cloudpaths.clear_cache)

        def denied(*_a):
            raise OSError(5, "access denied")
        for name in ("_sync_roots", "_classify_windows"):
            cloudpaths.clear_cache()
            with self.subTest(failing=name), mock.patch.object(cloudpaths, name, side_effect=denied):
                self.assertEqual(cloudpaths.classify(plain)["kind"], "unknown")
                warnings, allowed = cloud_decisions.require(store, plain / "rec.wav")
                self.assertEqual(len(warnings), 1)
                self.assertIn("Не удалось до конца проверить", warnings[0])
                self.assertIsNone(allowed)
        self.assertEqual(self.count(store), 0)

    def test_network_is_refused(self):
        with classify_as({}, {"kind": "network", "client": None, "basis": "unc"}):
            with self.assertRaises(cloud_decisions.CloudRefusal):
                cloud_decisions.require(self.store(), self.cloud_a / "rec.wav", self.ans("folder", "dialog", self.cloud_a))

    def test_cloud_asks_and_text_has_no_path(self):
        with self.clouds():
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(self.store(), self.cloud_a / "rec.wav")
        question = caught.exception.question
        self.assertEqual((question["client"], question["scopes"]), (PERSONAL, ["folder", "client"]))
        self.assertNotIn(str(self.root), question["text"])
        self.assertIn("OneDrive", question["text"])
        self.assertEqual(question["folder"], self.key(self.cloud_a))
        self.assertEqual(question["folder_path"], str(self.cloud_a.resolve()))

    def test_t276_3_summary_shows_folder_path(self):
        # T276-3: в окне подтверждения и в терминале видно, о какой папке вопрос
        with self.clouds():
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(self.store(), self.cloud_a / "rec.wav")
        for scope in ("folder", "client"):
            text = "\n".join(cloud_decisions.summary_lines(caught.exception.question, scope))
            self.assertIn(str(self.cloud_a.resolve()), text)

    def test_t276_2_answer_about_other_folder_is_a_question(self):
        # T276-2: ответ на вопрос о папке A не разрешает запуск записи из папки B и не записывается
        store = self.store()
        with self.clouds():
            for folder in (self.cloud_b, self.other):
                with self.assertRaises(cloud_decisions.CloudQuestion):
                    cloud_decisions.require(store, folder / "rec.wav", self.ans("folder", "screen", self.cloud_a))
                with self.assertRaises(cloud_decisions.CloudQuestion):
                    cloud_decisions.require(store, folder / "rec.wav", self.ans("client", "screen", self.cloud_a))
            with self.assertRaises(cloud_decisions.CloudQuestion):    # папка не названа — тоже не ответ
                cloud_decisions.require(store, self.cloud_a / "rec.wav", {"scope": "folder", "how": "dialog"})
        self.assertEqual(self.count(store), 0)

    def test_folder_answer_covers_only_that_folder(self):
        store = self.store()
        with self.clouds():
            self.assertEqual(cloud_decisions.require(store, self.cloud_a / "rec.wav",
                                                     self.ans("folder", "dialog", self.cloud_a)),
                             ([], self.key(self.cloud_a)))
            self.assertEqual(cloud_decisions.require(store, self.cloud_a / "rec.wav"), ([], None))
            with self.assertRaises(cloud_decisions.CloudQuestion):
                cloud_decisions.require(store, self.cloud_b / "rec.wav")
        row = store.cloud_decision("folder", cloud_decisions.folder_key(self.cloud_a.resolve()))
        self.assertEqual((row["decision"], row["client"], row["how"]), ("files", PERSONAL, "dialog"))

    def test_client_answer_covers_other_folders_of_that_client_only(self):
        store = self.store()
        with self.clouds():
            cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("client", "screen", self.cloud_a))
            self.assertEqual(cloud_decisions.require(store, self.cloud_b / "rec.wav"), ([], None))
            with self.assertRaises(cloud_decisions.CloudQuestion):
                cloud_decisions.require(store, self.other / "rec.wav")      # другой клиент — свой вопрос

    def test_off_mode_starts_but_stores_nothing(self):
        store = self.store()
        with self.clouds():
            warnings, allowed = cloud_decisions.require(store, self.cloud_a / "rec.wav",
                                                        self.ans("folder", "off", self.cloud_a))
            self.assertEqual(allowed, self.key(self.cloud_a))
            self.assertIn("не записан", warnings[0])
            with self.assertRaises(cloud_decisions.CloudQuestion):          # при следующем запуске — снова вопрос
                cloud_decisions.require(store, self.cloud_a / "rec.wav")
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM cloud_decisions").fetchone()[0], 0)

    def test_answer_not_from_human_is_a_question(self):
        store = self.store()
        with self.clouds():
            for answer in (self.ans("folder", "model", self.cloud_a), self.ans("all", "dialog", self.cloud_a), {}):
                with self.assertRaises(cloud_decisions.CloudQuestion):
                    cloud_decisions.require(store, self.cloud_a / "rec.wav", answer)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM cloud_decisions").fetchone()[0], 0)

    def test_unknown_client_allows_only_folder(self):
        with classify_as({self.cloud_a: {"kind": "cloud", "client": None, "basis": "tag"}}):
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(self.store(), self.cloud_a / "rec.wav",
                                        self.ans("client", "dialog", self.cloud_a))
        self.assertEqual(caught.exception.question["scopes"], ["folder"])

    def test_t276b_1_unknown_providers_get_no_shared_client_answer(self):
        # T276b-1: два разных неопознанных провайдера SyncRootManager приходят с общим именем «облако»;
        # «для всех папок» им не предлагается и не принимается, ответ для папки одного не разрешает другой
        unknown = {"kind": "cloud", "client": "облако", "basis": "sync_root"}
        store = self.store()
        with classify_as({self.cloud_a: unknown, self.other: unknown}):
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("client", "dialog", self.cloud_a))
            question = caught.exception.question
            self.assertEqual((question["scopes"], question["client"]), (["folder"], ""))
            self.assertNotIn("для всех папок", question["text"])
            self.assertNotIn("для всех папок", "\n".join(cloud_decisions.summary_lines(question, "folder")))
            cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("folder", "dialog", self.cloud_a))
            with self.assertRaises(cloud_decisions.CloudQuestion):
                cloud_decisions.require(store, self.other / "rec.wav")
        self.assertIsNone(store.cloud_decision("client", "облако"))
        self.assertEqual(self.count(store), 1)

    def test_t276b_1_known_clients_keep_their_own_answer(self):
        self.assertIn("OneDrive", cloud_decisions.KNOWN_CLIENTS)
        self.assertIn("Яндекс Диск", cloud_decisions.KNOWN_CLIENTS)
        self.assertNotIn("облако", cloud_decisions.KNOWN_CLIENTS)

    def test_o276_1_personal_answer_does_not_cover_business(self):
        # О276-1: «для всех папок» о личном OneDrive не разрешает рабочий OneDrive (и его SharePoint) без вопроса
        business = self.root / "Org" / "c"
        business.mkdir(parents=True)
        (business / "rec.wav").write_bytes(b"RIFF")
        work = {"kind": "cloud", "client": "OneDrive", "basis": "sync_root", "account": "Business1"}
        store = self.store()
        with classify_as({self.cloud_a: CLOUD, self.cloud_b: CLOUD, business: work}):
            cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("client", "dialog", self.cloud_a))
            self.assertEqual(cloud_decisions.require(store, self.cloud_b / "rec.wav"), ([], None))   # та же учётная
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(store, business / "rec.wav")
        question = caught.exception.question
        self.assertEqual(question["scopes"], ["folder", "client"])
        self.assertIn("рабочая учётная запись Business1", question["text"])
        self.assertEqual(self.count(store), 1)

    def test_o276_1_account_not_determined_offers_only_folder(self):
        # О276-1: учётная запись не определилась (папка по среде или реестру клиента, тег без корня, Cloud Files API) —
        # только «для этой папки»; ответ «для всех» не принимается и не записывается
        store = self.store()
        for basis in ("client_folder", "tag", "cf_api"):
            with self.subTest(basis=basis), \
                    classify_as({self.cloud_a: {"kind": "cloud", "client": "OneDrive", "basis": basis}}):
                with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                    cloud_decisions.require(store, self.cloud_a / "rec.wav")
                self.assertEqual(caught.exception.question["scopes"], ["folder"])
                self.assertNotIn("для всех папок", caught.exception.question["text"])
                with self.assertRaises(cloud_decisions.CloudQuestion):
                    cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("client", "dialog", self.cloud_a))
        self.assertEqual(self.count(store), 0)

    def test_o276_1_account_is_named_to_human_and_stored_hashed(self):
        # О276-1: в вопросе — клиент и учётная запись без её номера; в базе — хэш; другая учётная запись — свой вопрос
        yandex = {"kind": "cloud", "client": "Яндекс Диск", "basis": "sync_root", "account": "1234567890"}
        other = dict(yandex, account="987654321")
        store = self.store()
        with classify_as({self.cloud_a: yandex, self.cloud_b: other}):
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(store, self.cloud_a / "rec.wav")
            question = caught.exception.question
            self.assertIn("для всех папок Яндекс Диск (только эта учётная запись)", question["text"])
            self.assertNotIn("1234567890", json.dumps(question, ensure_ascii=False))
            cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("client", "terminal", self.cloud_a))
            with self.assertRaises(cloud_decisions.CloudQuestion):
                cloud_decisions.require(store, self.cloud_b / "rec.wav")
        rows = store.db.execute("SELECT scope, key, client FROM cloud_decisions").fetchall()
        self.assertEqual([tuple(r) for r in rows],
                         [("client", cloud_decisions.client_key("Яндекс Диск", "1234567890"),
                           "Яндекс Диск (только эта учётная запись)")])
        self.assertNotIn("1234567890", str(tuple(rows[0])))
        self.assertEqual(cloud_decisions.client_label("OneDrive", "Personal"), "OneDrive (личная учётная запись)")

    def test_o276_5_real_key_form_keeps_root_id_out_of_label_and_store(self):
        # О276-5: настоящее имя ключа — «OneDrive!SID!Personal|<32 hex>»: подпись по слоту, идентификатора нет ни в
        # вопросе (окно, экран, ответ ИИ-агенту), ни в колонке client; различение — по полному имени (хэш)
        hex_id = re.compile(r"[0-9a-fA-F]{32}")
        personal = dict(CLOUD, account="Personal|0123456789abcdef0123456789ABCDEF")
        work = dict(CLOUD, account="Business1|fedcba9876543210fedcba9876543210")
        odd = dict(CLOUD, account="Business|1234567890")
        store = self.store()
        cases = ((self.cloud_a, personal, PERSONAL), (self.cloud_b, work, "OneDrive (рабочая учётная запись Business1)"),
                 (self.other, odd, "OneDrive (рабочая учётная запись)"))
        with classify_as({folder: info for folder, info, _label in cases}):
            for folder, info, label in cases:
                with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                    cloud_decisions.require(store, folder / "rec.wav")
                question = caught.exception.question
                self.assertEqual(question["client"], label)
                self.assertIn("для всех папок " + label, question["text"])
                # то, что уходит из core.cloud_question
                shown = json.dumps({k: question[k] for k in ("text", "client", "scopes")}, ensure_ascii=False)
                self.assertIsNone(hex_id.search(shown))
                # пути папки: во временной папке (self.root) может быть 32-значный hex в имени, поэтому ищем только в той
                # части пути, которую задал сам тест (ниже self.root); идентификатор корня в путях тоже не нужен
                for key in ("folder", "folder_path"):
                    below_root = re.sub(re.escape(str(self.root)), "", str(question[key]), flags=re.IGNORECASE)
                    self.assertIsNone(hex_id.search(below_root), key)
                self.assertNotIn("|", question["client"])
                self.assertNotIn("1234567890", shown)
                cloud_decisions.require(store, folder / "rec.wav", self.ans("client", "screen", folder))
        rows = store.db.execute("SELECT key, client FROM cloud_decisions ORDER BY rowid").fetchall()
        self.assertEqual([r[1] for r in rows], [label for _f, _i, label in cases])
        self.assertEqual(len({r[0] for r in rows}), 3)
        for key, client in rows:
            self.assertIsNone(hex_id.search(client))
            self.assertNotIn("|", key + client)
        # тот же слот с другим идентификатором корня — другой ключ: ответ на него не переходит
        self.assertNotEqual(cloud_decisions.client_key("OneDrive", "Personal|" + "a" * 32),
                            cloud_decisions.client_key("OneDrive", "Personal|" + "b" * 32))

    def test_o276_2_name_basis_offers_only_folder(self):
        # О276-2: папка «похожа на облачную по имени» — «для всех папок» не предлагается, даже если учётная запись задана
        store = self.store()
        for info in ({"kind": "cloud", "client": "OneDrive", "basis": "name"},
                     {"kind": "cloud", "client": "OneDrive", "basis": "name", "account": "Personal"}):
            with self.subTest(info=info), classify_as({self.cloud_a: info}):
                with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                    cloud_decisions.require(store, self.cloud_a / "rec.wav")
                self.assertEqual(caught.exception.question["scopes"], ["folder"])
                with self.assertRaises(cloud_decisions.CloudQuestion):
                    cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("client", "dialog", self.cloud_a))
        self.assertEqual(self.count(store), 0)

    @unittest.skipUnless(os.name == "nt", "детектор облака — только Windows")
    def test_o276_1_real_detector_tells_accounts_apart(self):
        # О276-1 с настоящим cloudpaths.classify: два корня SyncRootManager одного клиента с разными учётными записями
        personal, work = self.root / "rootP" / "x", self.root / "rootW" / "y"
        for folder in (personal, work):
            folder.mkdir(parents=True)
            (folder / "rec.wav").write_bytes(b"RIFF")
        roots = [("OneDrive", str(personal.parent.resolve()), "Personal"),
                 ("OneDrive", str(work.parent.resolve()), "Business1")]
        store = self.store()
        cloudpaths.clear_cache()
        self.addCleanup(cloudpaths.clear_cache)
        with mock.patch.object(cloudpaths, "_sync_roots", lambda: roots), \
                mock.patch.object(cloudpaths, "_client_folders", lambda: []), \
                mock.patch.object(cloudpaths, "_cf_sync_root", lambda directory: False):
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(store, personal / "rec.wav")
            self.assertIn("личная учётная запись", caught.exception.question["text"])
            cloud_decisions.require(store, personal / "rec.wav", self.ans("client", "dialog", personal))
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(store, work / "rec.wav")
        self.assertIn("Business1", caught.exception.question["text"])

    @unittest.skipUnless(os.name == "nt", "короткие имена 8.3 — только Windows")
    def test_short_8dot3_name_gets_the_same_folder_key(self):
        # длинное и короткое (8.3) имя одной папки — один ключ: Path.resolve() на Windows отдаёт длинное имя
        import ctypes
        from ctypes import wintypes
        long_dir = self.root / "Длинное имя папки записи"
        long_dir.mkdir()
        (long_dir / "rec.wav").write_bytes(b"RIFF")
        get_short = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        get_short.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        buf = ctypes.create_unicode_buffer(1024)
        n = get_short(str(long_dir), buf, len(buf))
        short = buf.value if 0 < n < len(buf) else ""
        if not short or os.path.normcase(short) == os.path.normcase(str(long_dir)):
            self.skipTest("на этом томе короткие имена 8.3 не создаются")
        short_dir = Path(short)
        self.assertNotEqual(os.path.normcase(str(short_dir)), os.path.normcase(str(long_dir)))
        self.assertEqual(cloud_decisions.folder_key(cloud_decisions.documents_folder(short_dir / "rec.wav")),
                         self.key(long_dir))
        store = self.store()
        with classify_as({long_dir.resolve(): CLOUD}):
            cloud_decisions.require(store, long_dir / "rec.wav", self.ans("folder", "dialog", long_dir))
            self.assertEqual(cloud_decisions.require(store, short_dir / "rec.wav"), ([], None))

    def test_name_basis_is_also_asked_with_note(self):
        with classify_as({self.cloud_a: {"kind": "cloud", "client": "Dropbox", "basis": "name"}}):
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(self.store(), self.cloud_a / "rec.wav")
        self.assertIn("если эта папка не синхронизируется", caught.exception.question["text"])

    def test_first_answer_on_old_store_makes_backup_and_table(self):
        self.drop_table()
        store = self.store()
        with self.clouds():
            cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("folder", "terminal", self.cloud_a))
        self.assertTrue(store.has_cloud_decisions())
        self.assertEqual(len(list((self.db.parent / "db-backups").glob("state-before-cloud-decisions-*"))), 1)


class LinkTests(Base):
    """T276-4: аудио — ссылка; вопрос и ответ — о папке, где worker создаст документы (папка цели ссылки)."""

    def linked(self, link_folder, target_folder):
        """Подмена разрешения ссылки: аудио в link_folder ведёт в target_folder (как Path.resolve у symlink)."""
        def fake(audio_path):
            folder = cloud_decisions.folder_of(audio_path)
            if os.path.normcase(str(folder)) == os.path.normcase(str(link_folder)):
                return Path(target_folder).resolve()
            return folder.resolve()
        return mock.patch.object(cloud_decisions, "documents_folder", side_effect=fake)

    def test_local_link_to_cloud_file_asks_about_target_folder(self):
        local = self.root / "local"
        local.mkdir()
        store = self.store()
        with self.clouds(), self.linked(local, self.cloud_b):
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(store, local / "rec.wav")
            question = caught.exception.question
            self.assertEqual(question["folder"], self.key(self.cloud_b))
            self.assertEqual(question["folder_path"], str(self.cloud_b.resolve()))
            _, allowed = cloud_decisions.require(store, local / "rec.wav", self.ans("folder", "dialog", self.cloud_b))
        self.assertEqual(allowed, self.key(self.cloud_b))
        self.assertIsNotNone(store.cloud_decision("folder", self.key(self.cloud_b)))
        self.assertIsNone(store.cloud_decision("folder", self.key(local)))

    def test_cloud_link_to_other_cloud_folder_is_about_target(self):
        store = self.store()
        with self.clouds(), self.linked(self.cloud_a, self.cloud_b):
            with self.assertRaises(cloud_decisions.CloudQuestion):     # ответ о папке ссылки — не ответ
                cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("folder", "dialog", self.cloud_a))
            cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("folder", "dialog", self.cloud_b))
        self.assertIsNone(store.cloud_decision("folder", self.key(self.cloud_a)))
        self.assertIsNotNone(store.cloud_decision("folder", self.key(self.cloud_b)))

    def test_cloud_link_to_local_file_needs_no_question(self):
        local = self.root / "local"
        local.mkdir()
        with self.clouds(), self.linked(self.cloud_a, local):
            self.assertEqual(cloud_decisions.require(self.store(), self.cloud_a / "rec.wav"), ([], None))

    def test_network_link_is_refused_before_resolving(self):
        with classify_as({self.cloud_a: {"kind": "network", "client": None, "basis": "unc"}}), \
                mock.patch.object(cloud_decisions, "documents_folder") as resolve:
            with self.assertRaises(cloud_decisions.CloudRefusal):
                cloud_decisions.require(self.store(), self.cloud_a / "rec.wav")
        resolve.assert_not_called()

    def test_worker_permission_for_other_folder_does_not_create_folder(self):
        # разрешение запуска — ключ папки; worker с папкой документов в другом месте спрашивает базу заново
        out_dir = self.cloud_b / "rec.rus-transcriber"
        with self.clouds():
            with self.assertRaises(RuntimeError):
                cloud_decisions.prepare_folder(self.store(), self.cloud_b / "rec.wav", out_dir,
                                               cloud_allowed=self.key(self.cloud_a))
            with self.assertRaises(RuntimeError):                      # прежний вид разрешения — не ключ
                cloud_decisions.prepare_folder(self.store(), self.cloud_b / "rec.wav", out_dir, cloud_allowed=True)
        self.assertFalse(os.path.lexists(out_dir))

    def test_real_symlink_resolves_to_target_folder(self):
        local = self.root / "local"
        local.mkdir()
        link = local / "rec.wav"
        try:
            os.symlink(self.cloud_b / "rec.wav", link)
        except (OSError, NotImplementedError) as ex:
            self.skipTest(f"символьную ссылку создать нельзя: {ex}")
        self.assertEqual(cloud_decisions.folder_key(cloud_decisions.documents_folder(link)), self.key(self.cloud_b))
        with self.clouds():
            with self.assertRaises(cloud_decisions.CloudQuestion) as caught:
                cloud_decisions.require(self.store(), link)
        self.assertEqual(caught.exception.question["folder"], self.key(self.cloud_b))


class WorkerFolderTests(Base):
    def test_folder_is_not_created_without_answer(self):
        out_dir = self.cloud_a / "rec.rus-transcriber"
        with self.clouds():
            with self.assertRaises(RuntimeError) as caught:
                cloud_decisions.prepare_folder(self.store(), self.cloud_a / "rec.wav", out_dir)
        self.assertIn("Документы записи не созданы", str(caught.exception))
        self.assertFalse(os.path.lexists(out_dir))

    def test_folder_is_created_with_answer_or_allowed_start(self):
        store = self.store()
        with self.clouds():
            cloud_decisions.prepare_folder(store, self.cloud_b / "rec.wav", self.cloud_b / "rec.rus-transcriber",
                                           cloud_allowed=self.key(self.cloud_b))
            cloud_decisions.require(store, self.cloud_a / "rec.wav", self.ans("folder", "dialog", self.cloud_a))
            cloud_decisions.prepare_folder(store, self.cloud_a / "rec.wav", self.cloud_a / "rec.rus-transcriber")
        self.assertTrue((self.cloud_a / "rec.rus-transcriber").is_dir())
        self.assertTrue((self.cloud_b / "rec.rus-transcriber").is_dir())

    def test_place_that_root_check_refuses_gets_no_folder(self):
        out_dir = self.cloud_a / "rec.rus-transcriber"
        with classify_as({}), mock.patch.object(documents, "checked_root",
                                                side_effect=ValueError("only local fixed drives are supported")):
            with self.assertRaises(RuntimeError) as caught:
                cloud_decisions.prepare_folder(self.store(), self.cloud_a / "rec.wav", out_dir,
                                               cloud_allowed=self.key(self.cloud_a))
        self.assertIn("создать нельзя", str(caught.exception))
        self.assertFalse(os.path.lexists(out_dir))

    def test_network_gets_no_folder(self):
        out_dir = self.cloud_a / "rec.rus-transcriber"
        with classify_as({}, {"kind": "network", "client": None, "basis": "drive"}):
            with self.assertRaises(RuntimeError):
                cloud_decisions.prepare_folder(self.store(), self.cloud_a / "rec.wav", out_dir)
        self.assertFalse(os.path.lexists(out_dir))


class ReparseTagTests(unittest.TestCase):
    """А6: в _not_reparse разрешены только точные значения тегов Cloud Files; иное — отказ, у корня и у родителя."""

    REFUSED = {"MOUNT_POINT (junction)": 0xA0000003, "SYMLINK": 0xA000000C, "DEDUP": 0x80000013,
               "WOF": 0x80000017, "APPEXECLINK": 0x8000001B, "почти облако 0x9000101B": 0x9000101B,
               "маска 0x9000FFFA": 0x9000FFFA, "облако без бита 0x1000001A": 0x1000001A,
               "тег не прочитан": None, "тег 0": 0}

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="reparse-", dir=_TMP))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.parent = self.base / "parent"
        self.root = self.parent / "root"
        self.root.mkdir(parents=True)

    def test_exactly_sixteen_cloud_tags(self):
        self.assertEqual(len(documents.CLOUD_REPARSE_TAGS), 16)
        self.assertEqual(sorted(documents.CLOUD_REPARSE_TAGS),
                         [0x9000001A + n * 0x1000 for n in range(16)])
        for tag in documents.CLOUD_REPARSE_TAGS:
            self.assertEqual(tag & 0x20000000, 0, hex(tag))     # не «name surrogate»: не ссылка на другое место

    def marked(self, target, tag):
        """target получает атрибут 0x400 и тег tag; остальные пути — как есть."""
        real_lstat = Path.lstat
        target_key = os.path.normcase(str(target))

        def lstat(path):
            info = real_lstat(path)
            if os.path.normcase(str(path)) != target_key:
                return info
            return types.SimpleNamespace(st_mode=info.st_mode,
                                         st_file_attributes=getattr(info, "st_file_attributes", 0) | 0x400)

        def reparse_tag(path):
            return tag if os.path.normcase(str(path)) == target_key else 0
        return (mock.patch.object(Path, "lstat", lstat), mock.patch.object(documents, "_reparse_tag", reparse_tag))

    def check(self, target, tag):
        first, second = self.marked(target, tag)
        with first, second:
            return documents.checked_root(self.root)

    def test_other_tags_refused_at_root_and_parent(self):
        for where, target in (("корень", self.root), ("родитель", self.parent)):
            for name, tag in self.REFUSED.items():
                with self.subTest(where=where, tag=name):
                    with self.assertRaisesRegex(ValueError, "reparse point not allowed"):
                        self.check(target, tag)

    def test_cloud_tags_accepted_at_root_and_parent(self):
        for where, target in (("корень", self.root), ("родитель", self.parent)):
            for tag in (0x9000001A, 0x9000101A, 0x9000701A, 0x9000F01A):
                with self.subTest(where=where, tag=hex(tag)):
                    self.assertEqual(self.check(target, tag), self.root.resolve())

    def test_cloud_tag_on_file_is_accepted_other_refused(self):
        target = self.root / "doc.md"
        target.write_text("x", encoding="utf-8")
        for tag, ok in ((0x9000001A, True), (0xA0000003, False), (0x9000101B, False)):
            first, second = self.marked(target, tag)
            with self.subTest(tag=hex(tag)), first, second:
                if ok:
                    documents._not_reparse(target)
                else:
                    with self.assertRaises(ValueError):
                        documents._not_reparse(target)

    def test_symlink_mode_refused_even_with_cloud_tag(self):
        real_lstat = Path.lstat
        import stat as stat_mod

        def lstat(path):
            info = real_lstat(path)
            if path == self.root:
                return types.SimpleNamespace(st_mode=stat_mod.S_IFLNK | 0o777, st_file_attributes=0x400)
            return info
        with mock.patch.object(Path, "lstat", lstat), mock.patch.object(documents, "_reparse_tag",
                                                                       return_value=0x9000001A):
            with self.assertRaises(ValueError):
                documents._not_reparse(self.root)

    @unittest.skipUnless(os.name == "nt", "только Windows: настоящий junction")
    def test_real_junction_refused_at_root_and_parent(self):
        import _winapi
        target = self.base / "target"
        (target / "inner").mkdir(parents=True)
        link = self.base / "link"
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(lambda: os.rmdir(link) if os.path.lexists(link) else None)
        self.assertEqual(documents._reparse_tag(link), 0xA0000003)    # тег настоящий, читается без открытия
        with self.assertRaisesRegex(ValueError, "reparse point not allowed"):
            documents.checked_root(link)
        with self.assertRaisesRegex(ValueError, "reparse point not allowed"):
            documents.checked_root(link / "inner")


class EntryTests(Base):
    """Входы: ядро, MCP, экран, rt.py — вопрос до запуска, ответ только человека."""

    def core_patches(self, store_path):
        import core
        import recordings
        return [mock.patch.object(core.settings, "recording_backend", return_value="sqlite"),
                mock.patch.object(recordings, "SQLITE_RUNTIME_READY", True),
                mock.patch.object(recordings, "open_store", side_effect=lambda *a, **k: storage.open_store(store_path)),
                mock.patch.object(recordings, "operation_context", return_value={"actor_kind": "model"}),
                mock.patch.object(storage.Store, "current_identity", return_value={})]

    def run_core(self, fn):
        from contextlib import ExitStack
        import core
        with ExitStack() as stack:
            for patch in self.core_patches(self.db):
                stack.enter_context(patch)
            launch = stack.enter_context(mock.patch.object(core, "launch", return_value="job-1"))
            stack.enter_context(self.clouds())
            return fn(core), launch

    def test_core_transcription_asks_before_launch_and_passes_permission(self):
        import core
        audio = str(self.cloud_a / "rec.wav")
        with self.assertRaises(core.CloudQuestion):
            self.run_core(lambda c: c.start_transcription(audio))
        result, launch = self.run_core(lambda c: c.start_transcription(
            audio, cloud_answer=self.ans("folder", "dialog", self.cloud_a)))
        self.assertEqual(result["job_id"], "job-1")
        self.assertEqual(launch.call_args.kwargs["initial_state"]["cloud_allowed"], self.key(self.cloud_a))
        _, launch = self.run_core(lambda c: c.start_transcription(audio))       # ответ запомнен
        launch.assert_called_once()

    def test_core_workflow_asks_before_request_is_created(self):
        import core
        import workflow
        with mock.patch.object(workflow, "create") as create:
            with self.assertRaises(core.CloudQuestion):
                self.run_core(lambda c: c.start_workflow(str(self.cloud_a / "rec.wav"), {}))
        create.assert_not_called()

    def test_t276b_2_folder_changed_between_checks_is_a_question_not_interrupted(self):
        # T276b-2: ссылка перенаправилась между проверкой в start_workflow и запуском — новый вопрос человеку,
        # запрос закрыт, ничего не запущено (раньше общий except превращал вопрос в «interrupted» без вопроса)
        import core
        calls = []

        def moving(audio_path):
            calls.append(audio_path)
            return (self.cloud_a if len(calls) == 1 else self.cloud_b).resolve()
        with mock.patch.object(cloud_decisions, "documents_folder", side_effect=moving):
            with self.assertRaises(core.CloudQuestion) as caught:
                _, launch = self.run_core(lambda c: c.start_workflow(
                    str(self.cloud_a / "rec.wav"), {}, cloud_answer=self.ans("folder", "screen", self.cloud_a)))
        question = caught.exception.question
        self.assertEqual(question["folder"], self.key(self.cloud_b))
        request_id = question["closed_request_id"]
        store = self.store()
        self.assertEqual(store.db.execute("SELECT state FROM workflow_requests WHERE request_id=?",
                                          (request_id,)).fetchone()[0], "failed")   # T274f-3: закрыт, без повтора
        self.assertEqual(question["closed_state"], "failed")
        self.assertIsNotNone(store.cloud_decision("folder", self.key(self.cloud_a)))  # ответ был о папке A
        self.assertIsNone(store.cloud_decision("folder", self.key(self.cloud_b)))

    def test_t276b_2_screen_gets_409_with_new_question(self):
        import core
        import server  # noqa: F401  (тот же путь, что у MCP: CloudQuestion, а не «interrupted»)
        question = {"text": "Запись лежит в облачной папке OneDrive.", "client": "OneDrive",
                    "scopes": ["folder", "client"], "folder": "key-b", "folder_path": r"C:\OneDrive\b",
                    "closed_request_id": "r1"}
        with mock.patch.object(core, "start_workflow", side_effect=core.CloudQuestion(question)):
            import asyncio as _asyncio
            out = json.loads(_asyncio.run(server.start_workflow(str(self.cloud_a / "rec.wav"))))
        self.assertIn('cloud_documents="folder"', out["error"])
        self.assertEqual(out["cloud_question"]["folder"], "key-b")

    def test_core_network_is_refused_before_launch(self):
        import core
        with mock.patch.object(cloudpaths, "classify", return_value={"kind": "network", "client": None,
                                                                    "basis": "unc"}):
            for patch in self.core_patches(self.db):
                patch.start()
                self.addCleanup(patch.stop)
            with mock.patch.object(core, "launch") as launch:
                with self.assertRaisesRegex(core.CoreError, "сетевом диске"):
                    core.start_transcription(str(self.cloud_a / "rec.wav"))
            launch.assert_not_called()

    def test_mcp_answer_goes_through_confirm_and_refusal_starts_nothing(self):
        import confirm
        import core
        import server
        audio = str(self.cloud_a / "rec.wav")
        question = {"text": "Запись лежит в облачной папке OneDrive.", "client": "OneDrive",
                    "scopes": ["folder", "client"], "folder": "key-a", "folder_path": r"C:\OneDrive\a"}
        with mock.patch.object(core, "cloud_question", return_value=question), \
                mock.patch.object(core, "start_transcription", return_value={"job_id": "j", "file": audio}) as start, \
                mock.patch.object(confirm, "require", return_value="dialog") as req:
            out = asyncio.run(server.start_transcription(audio, cloud_documents="client"))
        self.assertEqual(json.loads(out)["job_id"], "j")
        self.assertEqual(start.call_args.kwargs["cloud_answer"], {"scope": "client", "how": "dialog", "folder": "key-a"})
        self.assertIn("всех папках OneDrive", "\n".join(req.call_args.args[2]))
        self.assertIn(r"C:\OneDrive\a", "\n".join(req.call_args.args[2]))      # T276-3: путь — в окне
        self.assertEqual(req.call_args.args[1]["folder"], "key-a")              # окна разных папок — разные
        with mock.patch.object(core, "cloud_question", return_value=question), \
                mock.patch.object(core, "start_transcription") as start, \
                mock.patch.object(confirm, "require", side_effect=confirm.NotConfirmed("Человек не подтвердил")):
            out = asyncio.run(server.start_transcription(audio, cloud_documents="folder"))
        self.assertIn("не подтвердил", out)
        start.assert_not_called()

    def test_mcp_without_answer_explains_and_off_mode_passes_off(self):
        import confirm
        import core
        import server
        audio = str(self.cloud_a / "rec.wav")
        question = {"text": "Запись лежит в облачной папке OneDrive.", "client": "OneDrive",
                    "scopes": ["folder", "client"], "folder": "key-a", "folder_path": r"C:\OneDrive\a"}
        with mock.patch.object(core, "start_transcription", side_effect=core.CloudQuestion(question)):
            out = asyncio.run(server.start_transcription(audio))
        self.assertIn('cloud_documents="folder"', out)
        self.assertIn("Не отвечайте за него", out)
        with mock.patch.object(core, "cloud_question", return_value=question), \
                mock.patch.object(core, "start_workflow", return_value={"request_id": "r"}) as start, \
                mock.patch.object(confirm, "require", return_value="off"):
            out = asyncio.run(server.start_workflow(audio, cloud_documents="folder"))
        self.assertEqual(json.loads(out)["request_id"], "r")
        self.assertEqual(start.call_args.kwargs["cloud_answer"], {"scope": "folder", "how": "off", "folder": "key-a"})
        out = asyncio.run(server.start_workflow(audio, cloud_documents="всё"))
        self.assertIn("error", json.loads(out))

    def test_rt_without_terminal_refuses_with_code_2(self):
        import core
        import rt
        question = {"text": "Запись лежит в облачной папке OneDrive.", "client": "OneDrive",
                    "scopes": ["folder", "client"], "folder": "key-a", "folder_path": r"C:\OneDrive\a"}
        calls = []

        def start(answer):
            calls.append(answer)
            if answer is None:
                raise core.CloudQuestion(question)
            return {"job_id": "j"}
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err), mock.patch.object(sys, "stdin", io.StringIO("1\n")):
            self.assertIsNone(rt.start_with_cloud_answer(start))          # «1» без терминала не принимается
        self.assertEqual(calls, [None])
        self.assertIn("Нужен настоящий терминал", err.getvalue())

    def test_rt_terminal_answers(self):
        import core
        import rt
        question = {"text": "Запись лежит в облачной папке OneDrive.", "client": "OneDrive",
                    "scopes": ["folder", "client"], "folder": "key-a", "folder_path": r"C:\OneDrive\a"}

        class Tty(io.StringIO):
            def isatty(self):
                return True
        for reply, expected in (("2", {"scope": "client", "how": "terminal", "folder": "key-a"}), ("нет", None),
                                ("", None)):
            calls = []

            def start(answer):
                calls.append(answer)
                if answer is None:
                    raise core.CloudQuestion(question)
                return {"job_id": "j"}
            err = io.StringIO()
            with self.subTest(reply=reply), mock.patch.object(sys, "stdin", Tty(reply + "\n")), \
                    mock.patch.object(sys, "stdout", Tty()), mock.patch.object(sys, "stderr", err), \
                    mock.patch.object(rt, "log"):
                result = rt.start_with_cloud_answer(start)
            self.assertIn(r"C:\OneDrive\a", err.getvalue())          # T276-3: путь папки — в терминале
            self.assertEqual(calls[1:], [expected] if expected else [])
            self.assertEqual(result is None, expected is None)


class ScreenTests(Base):
    def setUp(self):
        super().setUp()
        import http.client
        import threading
        from urllib.parse import urlsplit
        import paths
        import workflow_page
        self.http = http.client
        patcher = mock.patch.object(paths, "STATE_DB", self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.srv, url, _ = workflow_page.make_server(8790)
        self.prefix = urlsplit(url).path
        self.host = f"127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def post(self, path, body):
        conn = self.http.HTTPConnection(self.host, timeout=10)
        try:
            conn.request("POST", self.prefix + path, body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                         headers={"Host": self.host, "Content-Type": "application/json",
                                  "Origin": f"http://{self.host}"})
            response = conn.getresponse()
            return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()

    def screen_start(self, fake=None):
        import core

        def fake_start(audio_path, policy, cloud_answer=None):
            # настоящая проверка ядра (вопрос, запись ответа), без запроса процесса; соединение — в потоке сервера
            store = storage.open_store(self.db)
            try:
                return {"request_id": "r", "warnings": core._cloud_require(store, audio_path, cloud_answer)[0]}
            finally:
                store.close()
        return mock.patch.object(core, "start_workflow", side_effect=fake or fake_start)

    def test_screen_asks_and_server_requires_answer_with_ticket(self):
        audio = str(self.cloud_a / "rec.wav")
        body = {"audio": audio, "require_conspect": False, "allow_cloud_model": False}
        with self.clouds(), self.screen_start() as start:
            status, checked = self.post("api/start/check", {"audio": audio})
            self.assertEqual(status, 200)
            question = checked["cloud_question"]
            self.assertEqual(question["scopes"], ["folder", "client"])
            self.assertEqual(question["folder_path"], str(self.cloud_a.resolve()))
            status, refused = self.post("api/start", body)
            self.assertEqual(status, 409)
            self.assertTrue(refused["cloud_question"]["ticket"])           # новый вопрос — со своим билетом
            status, bad = self.post("api/start", {**body, "cloud_answer": "всё", "cloud_ticket": question["ticket"]})
            self.assertEqual(status, 400)
            status, started = self.post("api/start", {**body, "cloud_answer": "folder",
                                                      "cloud_ticket": refused["cloud_question"]["ticket"]})
            self.assertEqual((status, started["request_id"]), (200, "r"))
        self.assertEqual(start.call_args.kwargs["cloud_answer"],
                         {"scope": "folder", "how": "screen", "folder": self.key(self.cloud_a)})
        self.assertIsNotNone(self.store().cloud_decision("folder", self.key(self.cloud_a)))

    def test_t276_1_direct_answer_without_shown_question_is_refused(self):
        # T276-1: прямой запрос с ответом, без вопроса, показанного страницей, ничего не записывает и не запускает
        audio = str(self.cloud_a / "rec.wav")
        body = {"audio": audio, "require_conspect": False, "allow_cloud_model": False}
        with self.clouds(), self.screen_start() as start:
            for extra in ({}, {"cloud_ticket": ""}, {"cloud_ticket": "выдуманный"}):
                for answer in ("folder", "client"):
                    status, out = self.post("api/start", {**body, "cloud_answer": answer, **extra})
                    self.assertEqual(status, 400, (answer, extra))
                    self.assertIn("не относится к показанному вопросу", out["error"])
            status, checked = self.post("api/start/check", {"audio": audio})
            ticket = checked["cloud_question"]["ticket"]
            status, _ = self.post("api/start", {**body, "cloud_answer": "folder", "cloud_ticket": ticket})
            self.assertEqual(status, 200)
            status, _ = self.post("api/start", {**body, "cloud_answer": "client", "cloud_ticket": ticket})
            self.assertEqual(status, 400)                                  # билет одноразовый
        self.assertEqual(start.call_count, 1)
        store = self.store()
        self.assertEqual(self.count(store), 1)
        self.assertIsNone(store.cloud_decision("client", cloud_decisions.client_key("OneDrive", "Personal")))

    def test_t276_2_answer_for_record_a_is_not_applied_to_record_b(self):
        # T276-2: вопрос показан о записи в папке A, поле сменилось на запись B (другой клиент) — ответ не для B
        audio_a, audio_b = str(self.cloud_a / "rec.wav"), str(self.other / "rec.wav")
        with self.clouds(), self.screen_start() as start:
            _, checked = self.post("api/start/check", {"audio": audio_a})
            status, out = self.post("api/start", {"audio": audio_b, "require_conspect": False,
                                                  "allow_cloud_model": False, "cloud_answer": "client",
                                                  "cloud_ticket": checked["cloud_question"]["ticket"]})
        self.assertEqual(status, 400)
        start.assert_not_called()
        self.assertEqual(self.count(self.store()), 0)

    def test_t276_2_folder_changed_after_question_asks_again(self):
        # между вопросом и ответом папка документов записи стала другой (ссылка перенаправлена) — вопрос заново
        audio = str(self.cloud_a / "rec.wav")
        with self.clouds(), self.screen_start():
            _, checked = self.post("api/start/check", {"audio": audio})
            with mock.patch.object(cloud_decisions, "documents_folder", return_value=self.cloud_b.resolve()):
                status, out = self.post("api/start", {"audio": audio, "require_conspect": False,
                                                      "allow_cloud_model": False, "cloud_answer": "folder",
                                                      "cloud_ticket": checked["cloud_question"]["ticket"]})
        self.assertEqual(status, 409)
        self.assertEqual(out["cloud_question"]["folder"], self.key(self.cloud_b))
        self.assertEqual(self.count(self.store()), 0)

    def test_t276_2_page_sends_the_record_the_question_was_about(self):
        page = (Path(__file__).resolve().parent.parent / "workflow.html").read_text(encoding="utf-8")
        block = page[page.index("async function startRequest"):page.index('$("refresh").onclick')]
        start_fn = block[:block.index("function showCloudQuestion")]
        self.assertNotIn('$("audio").value', start_fn)              # не текущее поле, а запись вопроса
        self.assertIn("body.cloud_ticket = ticket", start_fn)
        self.assertIn("startRequest(audio, answer, q.ticket, gen)", block)
        self.assertIn('$("audio").addEventListener("input"', block)   # смена поля убирает старый вопрос

    def test_page_uses_own_buttons_not_browser_dialogs(self):
        page = (Path(__file__).resolve().parent.parent / "workflow.html").read_text(encoding="utf-8")
        start = page.index("function showCloudQuestion")
        block = page[start:page.index('$("refresh").onclick')]
        for word in ("confirm(", "alert(", "prompt("):
            self.assertNotIn(word, block)
        self.assertIn('post("api/start/check"', block)

    @unittest.skipUnless(shutil.which("node"), "нужен node: страница выполняется в node с подменой DOM")
    def test_t276b_3_late_answers_after_field_change_are_not_shown(self):
        # T276b-3: настоящий код кнопки запуска со страницы, в node; ответы сервера приходят после смены поля
        page = (Path(__file__).resolve().parent.parent / "workflow.html").read_text(encoding="utf-8")
        start = page.find("// Поколение поля записи")
        if start < 0:                    # страница до T276b-3 (для прогона на старой голове)
            start = page.index("async function startRequest")
        block = page[start:page.index('$("refresh").onclick')]
        harness = r"""
class El {
  constructor() { this.value = ""; this.checked = false; this.children = []; this.listeners = {}; this.textContent = "";
    this.className = ""; this.onclick = null; this.type = ""; }
  set innerHTML(v) { this.children = []; }
  get innerHTML() { return ""; }
  append(...n) { this.children.push(...n); }
  addEventListener(t, f) { this.listeners[t] = f; }
}
const els = {};
const $ = id => (els[id] ||= new El());
const document = {createElement: () => new El()};
function node(tag, text, cls) { const n = new El(); n.tag = tag; if (text) n.textContent = text; if (cls) n.className = cls; return n; }
let said = "";
function say(t) { said = t || ""; }
function speakerHints() { return {}; }
function openRequest() {}
function loadRequests() {}
const pending = [];
const post = (path, body) => new Promise((resolve, reject) => pending.push({path, body, resolve, reject}));
const tick = () => new Promise(r => setTimeout(r, 0));
const buttons = () => { const box = $("cloud-question"); const bar = box.children.find(c => c.tag === "div");
  return bar ? bar.children : []; };
const typeInto = v => { $("audio").value = v; $("audio").listeners.input(); };
const question = {text: "Запись лежит в облачной папке OneDrive.", client: "OneDrive", scopes: ["folder", "client"],
  folder: "key-a", folder_path: "A", ticket: "T1"};
BLOCK
(async () => {
  const out = {};
  // 1: поздний ответ проверки о записи A после смены поля на B — вопрос не показан, запуска нет
  typeInto("A.wav"); $("start").onclick(); await tick();
  typeInto("B.wav");
  pending.shift().resolve({cloud_question: question}); await tick(); await tick();
  out.late_check = {shown: $("cloud-question").children.length, posts: pending.length, said};
  // 2: поздний 409 после смены поля — новый вопрос не показан
  typeInto("A.wav"); $("start").onclick(); await tick();
  pending.shift().resolve({cloud_question: null}); await tick(); await tick();
  const start = pending.shift();
  typeInto("B.wav");
  const err = new Error("нужен ответ"); err.data = {cloud_question: question};
  start.reject(err); await tick(); await tick();
  out.late_409 = {start_audio: start.body.audio, shown: $("cloud-question").children.length, said};
  // 3: обычный путь — вопрос показан, кнопка «для этой папки» шлёт запись вопроса и билет
  typeInto("A.wav"); $("start").onclick(); await tick();
  pending.shift().resolve({cloud_question: question}); await tick(); await tick();
  out.normal_buttons = buttons().length;
  buttons()[0].onclick(); await tick();
  const answer = pending.shift();
  out.normal = {audio: answer.body.audio, cloud_answer: answer.body.cloud_answer, ticket: answer.body.cloud_ticket};
  // 4: вопрос показан, поле сменилось — кнопок нет
  typeInto("A.wav"); $("start").onclick(); await tick();
  pending.shift().resolve({cloud_question: question}); await tick(); await tick();
  typeInto("B.wav");
  out.after_change_buttons = buttons().length;
  console.log(JSON.stringify(out));
})();
""".replace("BLOCK", block)
        script = Path(tempfile.mkdtemp(prefix="page-", dir=_TMP)) / "page.js"
        script.write_text(harness, encoding="utf-8")
        import subprocess
        run = subprocess.run([shutil.which("node"), str(script)], capture_output=True, text=True, encoding="utf-8",
                             timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        out = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual(out["late_check"]["shown"], 0)
        self.assertEqual(out["late_check"]["posts"], 0)
        self.assertIn("Поле записи изменилось", out["late_check"]["said"])
        self.assertEqual(out["late_409"]["start_audio"], "A.wav")
        self.assertEqual(out["late_409"]["shown"], 0)
        self.assertIn("Поле записи изменилось", out["late_409"]["said"])
        self.assertEqual(out["normal_buttons"], 3)
        self.assertEqual(out["normal"], {"audio": "A.wav", "cloud_answer": "folder", "ticket": "T1"})
        self.assertEqual(out["after_change_buttons"], 0)


if __name__ == "__main__":
    unittest.main()
