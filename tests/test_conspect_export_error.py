"""Сбой выгрузки файлов конспекта после записи ревизии в базу: человек и агент получают понятную ошибку.

Ревизия конспекта фиксируется в базе раньше, чем пишутся его файлы (`recordings.save_conspect_files`). Если запись
файлов падает, наружу раньше уходил голый OSError или ValueError, и казалось, что конспект пропал. Теперь это
`documents.NotSynced` со словами: ревизия сохранена, файлы не обновлены, что делать. Три исхода:
сбой записи (программа допишет файлы сама), остановка журналом из-за правки файлов вне программы (выхода на экране
нет), внешняя правка файла без журнала (открытый конфликт, его решают на экране). Ошибки до записи в базу остаются
прежними. MCP-инструменты `conspect_link` и `conspect_render` возвращают такие ошибки строкой.
Синтетические записи; данные и установленная программа не затрагиваются.
"""
import atexit
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if "paths" not in sys.modules:   # папка данных — временная ДО первого импорта программы (test_data_safety)
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-export-error-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db_record as DB  # noqa: E402
import conspect  # noqa: E402
import conspect_export  # noqa: E402
import paths  # noqa: E402
import core  # noqa: E402
import documents  # noqa: E402
import recordings  # noqa: E402
import rt  # noqa: E402
import server  # noqa: E402
import storage  # noqa: E402
import test_conflict_replace  # noqa: E402
import test_p5_screen  # noqa: E402

NAME = "demo"
FILES = (".conspect.pending", ".conspect.json", ".conspect.md")
SAVED = "Свёртка записана в базу, но её файлы не обновлены"
STALE = "Файлы свёрток не обновлены"
SECRET = "Секретный текст свёртки"


def fail_replace(when):
    """Сбой os.replace на замене файла `conspect*`: when(номер замены с 1) -> нужно ли сбоить. Ошибка несёт путь."""
    real = os.replace
    calls = [0]

    def replace(src, dst):
        if Path(dst).name.endswith(FILES):
            calls[0] += 1
            if when(calls[0]):
                raise PermissionError(13, "Отказано в доступе", str(dst))
        return real(src, dst)

    return patch.object(os, "replace", side_effect=replace)


class ConspectExportErrorBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.jp, _, self.rid = DB.new_record(self, {"segments": [], "review": []}, self.dir.name, "demo")
        self.cj, self.cm = conspect.path_for(self.jp, NAME)

    def saved(self):
        return recordings.conspect_for_document(self.jp, NAME)

    def outbox(self):
        store, _ = recordings.open_for_document(self.jp)
        try:
            return [(row["revision"], row["state"]) for row in store.db.execute(
                "SELECT revision, state FROM conspect_outbox ORDER BY revision")]
        finally:
            store.close()

    def materialize(self):
        store, binding = recordings.open_for_document(self.jp)
        try:
            return recordings.materialize_conspects(store, binding["recording_id"])
        finally:
            store.close()

    def assert_clean_text(self, text):
        """Без путей к данным, без текста исходной ошибки и без содержимого конспекта."""
        for forbidden in (self.dir.name, str(self.jp), self.jp.name, "Errno", "Отказано в доступе", SECRET):
            self.assertNotIn(forbidden, text)

    def advance_source(self):
        """Новая ревизия стенограммы: пересборка даст следующую ревизию конспекта."""
        DB.put(self.jp, {"segments": [], "review": [], "speakers": ["Анна"]})


class ExportFailureAfterCommit(ConspectExportErrorBase):
    def test_creation_failure_says_saved_and_what_to_do(self):
        with fail_replace(lambda n: n == 3), self.assertRaises(documents.NotSynced) as caught:
            conspect.save_linked(self.jp, NAME, SECRET)
        error = caught.exception
        text = str(error)
        self.assertIsInstance(error, storage.StorageError)
        self.assertEqual(error.status, "error")
        self.assertIsInstance(error.__cause__, PermissionError)
        self.assertIn(SAVED, text)
        self.assertIn("Ничего не потеряно", text)
        self.assertIn("программа допишет файлы при следующей записи", text)
        self.assertIn("sync_recording_documents", text)
        self.assertNotIn("ручное восстановление", text)
        self.assert_clean_text(text)
        saved = self.saved()                                   # ревизия в базе, файлы ждут
        self.assertEqual((saved["revision"], saved["payload"]["template"]), (1, SECRET))
        self.assertEqual(self.outbox(), [(1, "pending")])
        self.assertTrue(conspect._journal_path(self.jp).exists())

    def test_next_export_completes_the_files(self):
        with fail_replace(lambda n: n == 3), self.assertRaises(documents.NotSynced):
            conspect.save_linked(self.jp, NAME, SECRET)
        self.assertEqual(self.materialize(), [(self.saved()["conspect_id"], 1)])
        saved = self.saved()
        self.assertEqual((self.cj.read_bytes(), self.cm.read_bytes()), (saved["json"], saved["md"]))
        self.assertEqual(self.outbox(), [(1, "synced")])
        self.assertFalse(conspect._journal_path(self.jp).exists())

    def test_repeat_of_creation_is_refused_without_a_second_revision(self):
        """Повтор создания под тем же названием отказывает прежним кодом: ревизия 1 уже в базе."""
        with fail_replace(lambda n: n == 3), self.assertRaises(documents.NotSynced):
            conspect.save_linked(self.jp, NAME, SECRET)
        with self.assertRaisesRegex(storage.Conflict, "conspect already exists"):
            conspect.save_linked(self.jp, NAME, "Другой текст")
        self.assertEqual(self.saved()["revision"], 1)
        self.assertEqual(self.saved()["payload"]["template"], SECRET)

    def test_rerender_failure_keeps_new_revision_and_says_so(self):
        conspect.save_linked(self.jp, NAME, SECRET)
        self.advance_source()
        with fail_replace(lambda n: n == 2), self.assertRaises(documents.NotSynced) as caught:
            conspect.rerender(self.jp, NAME)
        self.assertIn(SAVED, str(caught.exception))
        self.assert_clean_text(str(caught.exception))
        self.assertEqual(self.saved()["revision"], 2)
        self.assertEqual(self.outbox(), [(1, "synced"), (2, "pending")])

    def test_refresh_of_pending_revision_failure_is_clear(self):
        """refresh_conspects (sync_recording_documents, применение ответов): дописывание прежней очереди."""
        with fail_replace(lambda n: n == 3), self.assertRaises(documents.NotSynced):
            conspect.save_linked(self.jp, NAME, SECRET)
        store, binding = recordings.open_for_document(self.jp)
        try:
            with fail_replace(lambda n: n == 2), self.assertRaises(documents.NotSynced) as caught:
                recordings.refresh_conspects(store, binding["recording_id"], self.jp)
        finally:
            store.close()
        self.assertTrue(str(caught.exception).startswith(STALE), str(caught.exception))
        self.assertNotIn("записана в базу", str(caught.exception))   # новой ревизии здесь никто не сохранял
        self.assertIn("Ничего не потеряно", str(caught.exception))
        self.assert_clean_text(str(caught.exception))
        self.assertEqual(self.outbox(), [(1, "pending")])

    def test_journal_stop_after_commit_is_named_and_gives_no_false_advice(self):
        """Файлы пары изменены вне программы после прерванной записи, журнал не восстановлен: ревизия в базе,
        сказано, что выхода на экране нет. Правка вне программы появляется между проверкой в начале пересборки и
        записью: проверка в начале пересборки здесь пропущена."""
        conspect.save_linked(self.jp, NAME, SECRET)
        self.advance_source()
        with fail_replace(lambda n: n == 3), self.assertRaises(documents.NotSynced):
            conspect.rerender(self.jp, NAME)
        self.cm.write_bytes(b"external-edit")
        snapshot = (self.cj.read_bytes(), self.cm.read_bytes())
        journal = conspect._journal_path(self.jp)
        journal_bytes = journal.read_bytes()
        before = self.saved()["revision"]
        real = conspect.recover_pending
        calls = []

        def skip_first(path):
            calls.append(path)
            return False if len(calls) == 1 else real(path)

        self.advance_source_again()
        with patch.object(conspect, "recover_pending", side_effect=skip_first), \
                self.assertRaises(documents.NotSynced) as caught:
            conspect.rerender(self.jp, NAME)
        error = caught.exception
        text = str(error)
        self.assertEqual(error.status, "stopped")
        self.assertIsInstance(error.__cause__, ValueError)
        self.assertIn(SAVED, text)
        self.assertIn("изменены вне программы", text)
        self.assertIn("ручное восстановление", text)
        self.assertIn("не помогут", text)                      # повтор и синхронизация здесь не помогут
        self.assertNotIn("допишет файлы", text)
        self.assertNotIn("Откройте экран", text)
        self.assert_clean_text(text)
        self.assertGreater(self.saved()["revision"], before)    # ревизия записана
        self.assertEqual((self.cj.read_bytes(), self.cm.read_bytes()), snapshot)    # файлы и журнал не тронуты
        self.assertEqual(journal.read_bytes(), journal_bytes)
        self.assertEqual(self.outbox()[-1], (self.saved()["revision"], "pending"))
        self.assertEqual(core.list_conspect_conflicts(self.rid), [])     # на экране конфликтов этого случая нет
        with self.assertRaisesRegex(ValueError, "изменились после сбоя"):    # а сама проверка журнала прежняя
            self.materialize()

    def advance_source_again(self):
        DB.put(self.jp, {"segments": [], "review": [], "speakers": ["Анна", "Борис"]})

    def test_outside_edit_without_journal_points_to_conflict_screen(self):
        """Файл правили вне программы, журнала нет: исключения нет, ревизия в базе, конфликт открыт на экране."""
        conspect.save_linked(self.jp, NAME, SECRET)
        self.cm.write_bytes(b"external-edit")
        self.advance_source()
        with self.assertRaises(documents.NotSynced) as caught:
            conspect.rerender(self.jp, NAME)
        error = caught.exception
        text = str(error)
        self.assertEqual(error.status, "changed")
        self.assertIsNone(error.__cause__)
        self.assertIn(SAVED, text)
        self.assertIn("изменили вне программы", text)
        self.assertIn("экран конфликтов", text)
        self.assertIn("list_conspect_conflicts", text)
        self.assertNotIn("допишет файлы", text)
        self.assert_clean_text(text)
        self.assertEqual(self.saved()["revision"], 2)
        self.assertEqual(self.outbox(), [(1, "synced"), (2, "conflict")])
        self.assertEqual(self.cm.read_bytes(), b"external-edit")              # файл не тронут
        self.assertEqual(len(core.list_conspect_conflicts(self.rid)), 1)       # и выход действительно есть

    def test_refresh_error_report_has_no_class_name(self):
        """Правка стенограммы сохранена, пересборка конспекта не записала файлы: в отчёте слова, без имени класса."""
        conspect.save_linked(self.jp, NAME, SECRET)
        import transcript
        with fail_replace(lambda n: n == 2):
            report = transcript._refresh_conspects(self.jp)
        self.assertEqual(set(report), {"error"})
        self.assertTrue(report["error"].startswith(SAVED), report)
        self.assertNotIn("NotSynced", report["error"])


class JournalStopByOrigin(ConspectExportErrorBase):
    """Остановка журналом определяется по происхождению отказа (`conspect.recover_pending`), а не по тексту ошибки:
    битый JSON, неверное имя и неполная запись журнала — тоже «остановлено», повтор не обещан."""

    def refresh_error(self, journal_bytes):
        conspect.save_linked(self.jp, NAME, SECRET)
        journal = conspect._journal_path(self.jp)
        journal.write_bytes(journal_bytes)
        snapshot = (self.cj.read_bytes(), self.cm.read_bytes(), journal.read_bytes())
        store, binding = recordings.open_for_document(self.jp)
        try:
            with self.assertRaises(documents.NotSynced) as caught:
                recordings.refresh_conspects(store, binding["recording_id"], self.jp)
        finally:
            store.close()
        self.assertEqual((self.cj.read_bytes(), self.cm.read_bytes(), journal.read_bytes()), snapshot)  # не тронуты
        return caught.exception

    def assert_stopped(self, error):
        text = str(error)
        self.assertEqual(error.status, "stopped")
        self.assertIsInstance(error.__cause__, recordings.JournalStop)
        self.assertTrue(text.startswith(STALE), text)
        self.assertIn("ручное восстановление", text)
        self.assertIn("не помогут", text)
        self.assertNotIn("допишет файлы", text)
        self.assertNotIn("Закройте программы", text)
        self.assertNotIn("записана в базу", text)
        self.assert_clean_text(text)

    def test_broken_json_journal_is_stopped(self):
        error = self.refresh_error(b"not json")
        self.assert_stopped(error)
        self.assertIsInstance(error.__cause__.__cause__, json.JSONDecodeError)

    def test_wrong_name_in_journal_is_stopped(self):
        record = {"version": 1, "files": [{"name": "../other.conspect.json", "old": None,
                                            "old_hash": "a", "new_hash": "b"}]}
        error = self.refresh_error(json.dumps(record).encode("utf-8"))
        self.assert_stopped(error)
        self.assertIsInstance(error.__cause__.__cause__, ValueError)

    def test_journal_missing_a_field_is_stopped(self):
        error = self.refresh_error(json.dumps({"version": 1, "files": [{}]}).encode("utf-8"))
        self.assert_stopped(error)
        self.assertIsInstance(error.__cause__.__cause__, KeyError)

    def test_failure_to_read_the_journal_is_an_ordinary_error_not_a_stop(self):
        conspect.save_linked(self.jp, NAME, SECRET)
        conspect._journal_path(self.jp).write_bytes(b"{}")
        store, binding = recordings.open_for_document(self.jp)
        try:
            with patch.object(conspect, "recover_pending", side_effect=PermissionError(13, "занят")), \
                    self.assertRaises(documents.NotSynced) as caught:
                recordings.refresh_conspects(store, binding["recording_id"], self.jp)
        finally:
            store.close()
        self.assertEqual(caught.exception.status, "error")
        self.assertIn("повторите действие позже", str(caught.exception))


class OtherValueErrorsAreNotFileWriteFailures(ConspectExportErrorBase):
    """Проверка корня и пути (ValueError) не выдаётся за сбой записи файла; «записана в базу» — только после
    действительного сохранения ревизии."""
    BAD = ValueError("invalid relative path")

    def refresh(self):
        store, binding = recordings.open_for_document(self.jp)
        try:
            return recordings.refresh_conspects(store, binding["recording_id"], self.jp)
        finally:
            store.close()

    def test_refresh_without_conspects_does_not_claim_a_saved_conspect(self):
        self.assertIsNone(self.saved())
        with patch.object(recordings, "materialize_conspects", side_effect=self.BAD), \
                self.assertRaises(ValueError) as caught:
            self.refresh()
        self.assertIs(caught.exception, self.BAD)
        self.assertNotIsInstance(caught.exception, documents.NotSynced)
        with patch.object(recordings, "materialize_conspects", side_effect=PermissionError(13, "занят")), \
                self.assertRaises(PermissionError):      # свёрток нет: прежнее поведение и для OSError
            self.refresh()

    def test_refresh_with_conspects_passes_a_path_error_unchanged(self):
        conspect.save_linked(self.jp, NAME, SECRET)
        with patch.object(recordings, "materialize_conspects", side_effect=self.BAD), \
                self.assertRaises(ValueError) as caught:
            self.refresh()
        self.assertIs(caught.exception, self.BAD)

    def test_path_error_after_saving_is_not_advice_to_close_programs(self):
        with patch.object(recordings, "materialize_conspects", side_effect=self.BAD), \
                self.assertRaises(ValueError) as caught:
            conspect.save_linked(self.jp, NAME, SECRET)
        self.assertIs(caught.exception, self.BAD)
        self.assertNotIsInstance(caught.exception, documents.NotSynced)
        self.assertEqual(self.saved()["revision"], 1)               # ревизия в базе, ничего не потеряно

    def test_file_failure_after_saving_is_still_explained(self):
        with fail_replace(lambda n: n == 3), self.assertRaises(documents.NotSynced) as caught:
            conspect.save_linked(self.jp, NAME, SECRET)
        self.assertIn(SAVED, str(caught.exception))
        self.assertIn("Закройте программы", str(caught.exception))


def resolve(scope, case):
    return (core.resolve_document_conflict if scope == "document" else core.resolve_conspect_conflict)(
        case.rid, case.id)


class DecisionRecordedMessages(test_conflict_replace.ScreenCase):
    """core_conflicts._resolve_for_agent: сбой до записи решения и после него говорят разное."""
    DENIED = PermissionError(13, "Отказано в доступе", "D:\\секретная папка\\запись.md")
    RECORDED = "Решение записано, но файл ещё не обновлён: "
    NOT_RESOLVED = "Конфликт не разрешён: "

    def assert_words(self, text):
        for forbidden in ("Errno", "Отказано в доступе", "секретная папка", "запись.md", "Permission"):
            self.assertNotIn(forbidden, text)

    def test_failure_before_the_decision_says_not_resolved(self):
        for scope in test_conflict_replace.SCOPES:
            with self.subTest(scope=scope):
                case = self.conflict(scope)
                with patch.object(storage.Store, f"resolve_{scope}_conflict", side_effect=self.DENIED), \
                        self.assertRaises(core.CoreError) as caught:
                    resolve(scope, case)
                text = str(caught.exception)
                self.assertTrue(text.startswith(self.NOT_RESOLVED), text)
                self.assertNotIn("Решение записано", text)
                self.assert_words(text)
                self.assertEqual(len(self.open_rows(case.rec, scope)), 1)      # решения в базе нет

    def test_failure_after_the_decision_says_recorded(self):
        for scope, materializer in (("document", "materialize_recording"), ("conspect", "materialize_conspects")):
            with self.subTest(scope=scope):
                case = self.conflict(scope)
                with patch.object(recordings, materializer, side_effect=self.DENIED), \
                        self.assertRaises(core.CoreError) as caught:
                    resolve(scope, case)
                text = str(caught.exception)
                self.assertTrue(text.startswith(self.RECORDED), text)
                self.assertIn("допишет файл", text)
                self.assertNotIn("не разрешён", text)
                self.assert_words(text)
                self.assertEqual(self.open_rows(case.rec, scope), [])          # решение действительно в базе

    def test_journal_stop_after_the_decision_gives_no_false_advice(self):
        case = self.conflict("conspect")
        stop = recordings.JournalStop("файлы конспекта изменились после сбоя; требуется ручное восстановление")
        with patch.object(recordings, "materialize_conspects", side_effect=stop), \
                self.assertRaises(core.CoreError) as caught:
            resolve("conspect", case)
        text = str(caught.exception)
        self.assertTrue(text.startswith(self.RECORDED), text)
        self.assertIn("ручное восстановление", text)
        self.assertNotIn("допишет файл", text)
        self.assertEqual(self.open_rows(case.rec, "conspect"), [])

    def test_conspect_files_left_unwritten_are_told_in_words(self):
        case = self.conflict("conspect")
        with patch.object(recordings, "materialize_conspects", return_value=[]):
            result = resolve("conspect", case)
        self.assertIs(result["materialized"], False)
        self.assertIn(result["outcome"], ("later", "changed"))
        self.assertTrue(result["reason"].startswith("Свёртка записана в базу"), result["reason"])

    def test_successful_resolution_keeps_its_answer(self):
        for scope in test_conflict_replace.SCOPES:
            with self.subTest(scope=scope):
                case = self.conflict(scope)
                result = resolve(scope, case)
                self.assertIs(result["materialized"], True)
                self.assertNotIn("outcome", result)


class DisappearedAfterConfirmationIsInRussian(unittest.TestCase):
    CODES = ("external conspect file disappeared after confirmation",
             "external document disappeared after confirmation")

    def test_both_codes_are_translated_with_the_real_way_out(self):
        for code in self.CODES:
            with self.subTest(code=code):
                error = storage.Conflict(code)
                for text in (core.explain_error(error), core.say_error(error)):
                    self.assertRegex(text, "[А-Яа-я]")
                    self.assertNotIn("disappeared", text)
                    self.assertIn("пропал", text)
                    self.assertIn("rt.py screen", text)
                    self.assertIn("«Повторить»", text)
                    self.assertIn("«Скачать мою правку»", text)
        self.assertIn("свёртки", core.say_error(storage.Conflict(self.CODES[0])))
        self.assertIn("документа", core.say_error(storage.Conflict(self.CODES[1])))
        self.assertEqual(core.say_error(storage.Conflict("stale revisions")),
                         "Запись изменилась после показа. Обновите её и повторите действие.")


class RestoreRecordedMessages(unittest.TestCase):
    setUp = test_p5_screen.P5ServiceTests.setUp
    tearDown = test_p5_screen.P5ServiceTests.tearDown
    make_recording = test_p5_screen.P5ServiceTests.make_recording
    change_text = test_p5_screen.P5ServiceTests.change_text
    DENIED = DecisionRecordedMessages.DENIED

    def snapshot(self):
        ident, root_id, _ = self.make_recording()
        self.change_text(ident, root_id, "исправлено")
        return ident, core.prepare_restore_snapshot(ident, 1, 1)

    def assert_words(self, text):
        for forbidden in ("Errno", "Отказано в доступе", "секретная папка"):
            self.assertNotIn(forbidden, text)

    def test_failure_before_the_return_says_not_done(self):
        ident, snapshot = self.snapshot()
        with patch.object(storage.Store, "restore_with_document", side_effect=self.DENIED), \
                self.assertRaises(core.CoreError) as caught:
            core.restore_recording_revision(snapshot)
        text = str(caught.exception)
        self.assertTrue(text.startswith("Возврат не выполнен: "), text)
        self.assertNotIn("возвращена", text)
        self.assert_words(text)
        self.assertEqual(self.store.get_current(ident)["transcript"]["revision"], 2)

    def test_failure_after_the_return_says_returned_in_the_base(self):
        ident, snapshot = self.snapshot()
        with patch.object(recordings, "materialize_recording", side_effect=self.DENIED), \
                self.assertRaises(core.CoreError) as caught:
            core.restore_recording_revision(snapshot)
        text = str(caught.exception)
        self.assertTrue(text.startswith("Версия возвращена в базе, но файл ещё не обновлён: "), text)
        self.assertIn("допишет файл", text)
        self.assert_words(text)
        current = self.store.get_current(ident)["transcript"]
        self.assertEqual((current["revision"], current["payload"]["segments"][0]["words"][0]["w"]), (3, "слово"))


class ErrorsBeforeCommitAreUnchanged(ConspectExportErrorBase):
    def assert_no_revision(self):
        self.assertIsNone(self.saved())
        self.assertEqual(self.outbox(), [])

    def test_foreign_recording_is_refused_as_before(self):
        payload = json.dumps({"recording_id": "another", "name": NAME}).encode("utf-8")
        with self.assertRaises(storage.Conflict) as caught:
            recordings.save_conspect_files(self.jp, [(self.cj, payload), (self.cm, b"md")], create=True)
        self.assertEqual(str(caught.exception), "conspect belongs to another recording")
        self.assertNotIsInstance(caught.exception, documents.NotSynced)
        self.assert_no_revision()

    def test_bad_pair_and_bad_json_are_refused_as_before(self):
        with self.assertRaisesRegex(ValueError, "one JSON/Markdown pair"):
            recordings.save_conspect_files(self.jp, [(self.cj, b"{}")], create=True)
        with self.assertRaisesRegex(ValueError, "invalid conspect JSON"):
            recordings.save_conspect_files(self.jp, [(self.cj, b"not json"), (self.cm, b"md")], create=True)
        self.assert_no_revision()

    def test_corrupt_journal_before_commit_is_refused_as_before(self):
        """Журнал виден до записи в базу (проверка в начале save_linked): ValueError прежнего вида, ревизии нет."""
        conspect._journal_path(self.jp).write_bytes(b"not json")
        with self.assertRaises(ValueError) as caught:
            conspect.save_linked(self.jp, NAME, SECRET)
        self.assertNotIsInstance(caught.exception, documents.NotSynced)
        self.assertNotIn(SAVED, str(caught.exception))
        self.assert_no_revision()


class McpToolsReturnText(ConspectExportErrorBase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(server, "_status", return_value={"state": "done", "json": str(self.jp)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_link_failure_after_commit_is_a_string(self):
        with fail_replace(lambda n: n == 3):
            reply = server.conspect_link("job", SECRET, NAME)
        self.assertIsInstance(reply, str)
        self.assertTrue(reply.startswith("Ошибка: " + SAVED), reply)
        self.assert_clean_text(reply)
        self.assertEqual(self.saved()["revision"], 1)

    def test_repeat_of_link_explains_what_to_do(self):
        with fail_replace(lambda n: n == 3):
            server.conspect_link("job", SECRET, NAME)
        reply = server.conspect_link("job", "Другой текст", NAME)
        self.assertIsInstance(reply, str)
        self.assertTrue(reply.startswith("Ошибка: "), reply)
        self.assertIn("с таким названием уже есть", reply)
        self.assertIn("conspect_render", reply)
        self.assertIn("другим названием", reply)
        self.assertNotIn("already exists", reply)
        self.assertEqual(self.saved()["payload"]["template"], SECRET)

    def test_render_rebuilds_and_returns_markdown_after_failed_link(self):
        """Совет из ответа работает: conspect_render дописывает файлы и возвращает markdown."""
        with fail_replace(lambda n: n == 3):
            server.conspect_link("job", SECRET, NAME)
        reply = server.conspect_render("job", NAME)
        report = json.loads(reply)
        self.assertIn(SECRET, report[NAME]["markdown"])
        saved = self.saved()
        self.assertEqual((self.cj.read_bytes(), self.cm.read_bytes()), (saved["json"], saved["md"]))

    def test_render_failure_is_a_string(self):
        server.conspect_link("job", SECRET, NAME)
        self.advance_source()
        with fail_replace(lambda n: n == 2):
            reply = server.conspect_render("job", NAME)
        self.assertIsInstance(reply, str)
        self.assertTrue(reply.startswith("Ошибка: " + SAVED), reply)
        self.assert_clean_text(reply)
        self.assertEqual(self.saved()["revision"], 2)

    def test_successful_calls_keep_their_answer(self):
        linked = json.loads(server.conspect_link("job", SECRET, NAME))
        self.assertEqual(Path(linked["conspect_md"]), self.cm)
        rendered = json.loads(server.conspect_render("job", NAME, include_markdown=False))
        self.assertIn(NAME, rendered)
        self.assertNotIn("markdown", rendered[NAME])


class ExplicitConspectExport(ConspectExportErrorBase):
    def setUp(self):
        super().setUp()
        conspect.save_linked(self.jp, NAME, SECRET)
        self.revision = self.saved()
        self.conspect_id = self.revision["conspect_id"]
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.chosen = Path(self.directory.name).resolve()
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        data_dir = patch.object(paths, "DATA_DIR", Path(data.name).resolve())
        data_dir.start()
        self.addCleanup(data_dir.stop)

    def roots(self):
        store, _ = recordings.open_for_document(self.jp)
        try:
            return sorted(row[0] for row in store.db.execute("SELECT path FROM allowed_roots"))
        finally:
            store.close()

    def unavailable(self):
        """Штатная папка свёртки недоступна: подготовка предлагает запасную папку данных."""
        return patch.object(recordings, "materialize_conspects", side_effect=PermissionError(13, "нет доступа"))

    def make_link(self, link, target):
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
        self.addCleanup(self.drop_link, link)

    @staticmethod
    def drop_link(link):
        if not os.path.lexists(link):
            return
        if os.name == "nt":
            os.rmdir(link)       # снимает junction, не трогая папку назначения
        else:
            link.unlink()

    def check_bytes(self, result):
        self.assertEqual(result["revision"], self.revision["revision"])
        for kind in ("md", "json"):
            self.assertEqual(Path(result[kind]).read_bytes(), self.revision[kind])

    def test_explicit_folder_keeps_previous_conflict(self):
        self.cm.write_text("Изменено вручную", encoding="utf-8")
        with self.assertRaises(documents.NotSynced):
            conspect.rerender(self.jp, NAME)
        previous_file = self.cm.read_bytes()
        previous_outbox = self.outbox()
        current = self.saved()
        self.assertEqual(previous_outbox[-1], (current["revision"], "conflict"))
        plan = conspect_export.prepare(self.conspect_id, str(self.chosen))
        self.assertEqual(list(self.chosen.iterdir()), [])
        result = conspect_export.publish(plan)
        self.assertEqual(self.cm.read_bytes(), previous_file)
        self.assertEqual(self.outbox(), previous_outbox)
        for kind in ("md", "json"):
            self.assertEqual(Path(result[kind]).read_bytes(), current[kind])

    def test_retry_after_second_file_failure_recovers_the_pair(self):
        plan = conspect_export.prepare(self.conspect_id, str(self.chosen))
        link = os.link

        def fail_second(source, target):
            if target.suffix == ".json":
                raise PermissionError("сбой записи JSON")
            link(source, target)

        with patch.object(os, "link", side_effect=fail_second), self.assertRaisesRegex(storage.StorageError, "Свёртка в базе"):
            conspect_export.publish(plan)
        self.assertEqual([p.suffix for p in self.chosen.iterdir()], [".md"])
        self.check_bytes(conspect_export.publish(plan))
        self.check_bytes(conspect_export.publish(plan))
        self.assertEqual(len(list(self.chosen.iterdir())), 2)
        self.assertEqual(self.outbox(), [(1, "synced")])

    def test_fallback_is_created_after_confirmation_only(self):
        root = self.jp.parent
        moved = root.with_name(root.name + "-moved")
        root.rename(moved)
        self.addCleanup(moved.rename, root)
        with patch("confirm.require", side_effect=server.confirm.NotConfirmed("Отказано")):
            reply = asyncio.run(server.export_saved_conspect(self.conspect_id))
        self.assertIn("Отказано", reply)
        self.assertFalse((paths.DATA_DIR / conspect_export.FALLBACK).exists())
        with patch("confirm.require", return_value="dialog"):
            reply = asyncio.run(server.export_saved_conspect(self.conspect_id))
        result = json.loads(reply)
        self.check_bytes(result)
        self.assertEqual(Path(result["md"]).parent, paths.DATA_DIR / conspect_export.FALLBACK)

    def test_standard_export_checks_existing_files_and_keeps_foreign_edit(self):
        self.check_bytes(conspect_export.prepare(self.rid, name=NAME))
        self.cm.write_text("Изменено вручную", encoding="utf-8")
        with self.assertRaisesRegex(storage.Conflict, "занят или изменён"):
            conspect_export.prepare(self.conspect_id)
        self.assertEqual(self.cm.read_text(encoding="utf-8"), "Изменено вручную")
        self.assertFalse((paths.DATA_DIR / conspect_export.FALLBACK).exists())

    def test_destination_conflict_does_not_publish_the_other_file(self):
        plan = conspect_export.prepare(self.conspect_id, str(self.chosen))
        other = self.chosen / f"conspect-{self.conspect_id}-r1.conspect.json"
        other.write_bytes(b"foreign")
        with self.assertRaisesRegex(storage.Conflict, "занят или изменён"):
            conspect_export.publish(plan)
        self.assertEqual(list(self.chosen.iterdir()), [other])
        self.assertEqual(other.read_bytes(), b"foreign")

    def test_cli_writes_to_chosen_subfolder_after_terminal_confirmation(self):
        nested = self.chosen / "Отдельные свёртки"
        nested.mkdir()
        args = ["conspect-export", self.rid, "--name", NAME, "--dest", str(nested)]
        with patch.object(rt, "human_ok", return_value=False), patch.object(rt, "log"):
            self.assertEqual(rt.main(args), 2)
        self.assertEqual(list(nested.iterdir()), [])
        with patch.object(rt, "human_ok", return_value=True), patch.object(rt, "log"), patch.object(rt, "out") as out:
            self.assertEqual(rt.main(args), 0)
        self.check_bytes(out.call_args.args[0])

    def test_fallback_write_failure_keeps_revision_and_reports_destination(self):
        with patch.object(recordings, "materialize_conspects", side_effect=PermissionError(13, "папка без записи")):
            plan = conspect_export.prepare(self.conspect_id)
        self.assertFalse(Path(plan["folder"]).exists())
        with patch.object(os, "link", side_effect=PermissionError(13, "запасная папка без записи")):
            with self.assertRaisesRegex(storage.StorageError, "conspect-exports"):
                conspect_export.publish(plan)
        self.assertEqual(self.saved(), self.revision)
        self.assertEqual(self.outbox(), [(1, "synced")])

    def test_any_local_folder_is_accepted_and_not_registered(self):
        # Решение владельца 07.12.2026 (D356-1): любая существующая папка на локальном несъёмном диске,
        # выбранная человеком; корнем документов она не становится.
        before = self.roots()
        self.assertFalse(any(Path(root) == self.chosen for root in before))
        self.check_bytes(conspect_export.publish(conspect_export.prepare(self.conspect_id, str(self.chosen))))
        self.assertEqual(self.roots(), before)

    def test_missing_foreign_disk_service_and_git_folders_are_refused(self):
        with self.assertRaisesRegex(ValueError, "существующую папку на локальном несъёмном диске"):
            conspect_export.prepare(self.conspect_id, str(self.chosen / "нет такой"))
        local = storage.check_local_path

        def removable(path, **kwargs):     # выбранная папка — на съёмном или сетевом диске
            if Path(path).is_relative_to(self.chosen):
                raise ValueError("only local fixed drives are supported")
            return local(path, **kwargs)

        with patch.object(storage, "check_local_path", side_effect=removable):
            with self.assertRaisesRegex(ValueError, "не сетевую, не съёмную"):
                conspect_export.prepare(self.conspect_id, str(self.chosen))
        service = paths.DATA_DIR / "jobs"
        service.mkdir()
        with self.assertRaisesRegex(ValueError, "служебных каталогов"):
            conspect_export.prepare(self.conspect_id, str(service))
        (self.chosen / ".git").mkdir()
        with self.assertRaisesRegex(ValueError, "рабочей копии"):
            conspect_export.prepare(self.conspect_id, str(self.chosen))
        self.assertEqual(list(self.chosen.iterdir()), [self.chosen / ".git"])

    def test_junction_instead_of_fallback_or_chosen_folder_is_refused(self):
        outside = self.chosen / "снаружи"
        outside.mkdir()
        link = paths.DATA_DIR / conspect_export.FALLBACK
        self.make_link(link, outside)
        with self.unavailable(), self.assertRaisesRegex(ValueError, "ссылка"):
            conspect_export.prepare(self.conspect_id)
        with self.assertRaisesRegex(ValueError, "без ссылок"):
            conspect_export.prepare(self.conspect_id, str(link))
        self.drop_link(link)
        with self.unavailable():
            plan = conspect_export.prepare(self.conspect_id)
        self.assertTrue(plan["fallback"])
        self.make_link(link, outside)       # подмена между подтверждением и записью
        with self.assertRaisesRegex(ValueError, "ссылка"):
            conspect_export.publish(plan)
        self.assertEqual(list(outside.iterdir()), [])

if __name__ == "__main__":
    unittest.main()
