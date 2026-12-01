"""Синтетические проверки записи конспекта: журнал выгрузки пары из SQLite, сборка и подтверждение после смены
источника, гонки переименования и создания конспекта (всё на записи в базе).

Конспект — ревизия в базе; пара `.conspect.json`/`.conspect.md` рядом со стенограммой — её выгрузка
(`recordings.materialize_conspects` → `conspect._write_files_raw`). Выгрузка идёт через журнал
`.conspect.pending`, а `conspect.recover_pending` под блокировкой откатывает прерванную пару, если файлы не
правили извне. Прерывание и восстановление этого пути проверяет класс `ConspectExportRecovery`. Отличие от
прежней прямой записи: откат пары не теряет новую ревизию — она остаётся в очереди выгрузки (`conspect_outbox`)
и следующая выгрузка её дописывает."""
import os
import subprocess
import sys
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import conspect
import core
import documents
import paths
import recordings
import review_answers
import review_pack
import storage
import transcript
import db_record as DB  # У-2б: стенограмма — запись в базе


def shared_store(test, directory):
    """База теста, которую видят и дочерние процессы: папка данных `directory/data` (её `state.sqlite3`)
    в этом процессе (подмена paths.STATE_DB) и в дочерних (RUS_TRANSCRIBER_DATA). -> окружение дочерних."""
    data = Path(directory) / "data"
    data.mkdir()
    patcher = patch.object(paths, "STATE_DB", data / "state.sqlite3")
    patcher.start()
    test.addCleanup(patcher.stop)
    return dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
                PYTHONIOENCODING="utf-8")


class ConspectRecovery(unittest.TestCase):
    def test_corrupt_journal_blocks_new_write_without_touching_pair(self):
        with tempfile.TemporaryDirectory() as directory:
            jp = Path(directory) / "demo.transcript.json"
            cj, cm = conspect.path_for(jp, "demo")
            cj.write_bytes(b"old-json")
            cm.write_bytes(b"old-markdown")
            journal = conspect._journal_path(jp)
            journal.write_bytes(b"not json")
            with self.assertRaises(ValueError):
                conspect.save_linked(jp, "demo", "новый текст")
            self.assertEqual(cj.read_bytes(), b"old-json")
            self.assertEqual(cm.read_bytes(), b"old-markdown")
            self.assertEqual(journal.read_bytes(), b"not json")

    def test_render_reports_three_distinct_states(self):
        data = {"recording_id": "synthetic", "source_revision": 4, "segments": []}
        obj = {"recording_id": "synthetic", "analysis_revision": 3, "template": "", "quotes": {}}
        _, report = conspect.render(obj, data)
        self.assertEqual(report["assembly_revision"], 4)
        self.assertEqual(obj["assembly_revision"], 4)
        self.assertEqual(report["analysis_revision"], 3)
        self.assertTrue(report["analysis_needs_review"])
        self.assertEqual(report["external_publication"], "not_tracked")

    def test_readonly_render_reports_but_does_not_record_attempted_revision(self):
        data = {"recording_id": "synthetic", "source_revision": 4, "segments": []}
        obj = {"recording_id": "synthetic", "analysis_revision": 2, "assembly_revision": 3,
               "template": "", "quotes": {}}
        _, report = conspect.render(obj, data, update_last=False)
        self.assertEqual(report["rendered_source_revision"], 4)
        self.assertEqual(report["assembly_revision"], 3)
        self.assertEqual(obj["assembly_revision"], 3)

    def test_saved_assembly_and_human_analysis_diverge_after_source_change(self):
        with tempfile.TemporaryDirectory() as directory:
            data = {"segments": [], "review": []}
            jp, _, _ = DB.new_record(self, data, directory, "demo")
            created = conspect.save_linked(jp, "demo", "Конспект")
            self.assertEqual(created["assembly_revision"], 1)
            self.assertIsNone(created["analysis_revision"])
            with patch.object(core, "_done_json", return_value={"json": str(jp)}):
                snapshot = core.describe_conspect_confirmation("demo", "demo")
                core.confirm_conspect_analysis(snapshot)
            DB.put(jp, {**data, "speakers": ["Анна"]})          # новая ревизия источника (было source_revision = 2)
            report = conspect.rerender(jp, "demo")["demo"]
            saved = recordings.conspect_for_document(jp, "demo")["payload"]
            self.assertEqual(saved["assembly_revision"], 2)
            self.assertEqual(saved["analysis_revision"], 1)
            self.assertTrue(report["analysis_needs_review"])
            self.assertEqual(report["external_publication"], "not_tracked")

    def test_second_process_waits_for_recording_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            jp = Path(directory) / "demo.transcript.json"
            script = ("import conspect,sys; "
                      "print('ready',flush=True); "
                      "exec('with conspect.write_lock(sys.argv[1]):\\n print(\"acquired\",flush=True)')")
            with conspect.write_lock(jp):
                process = subprocess.Popen([sys.executable, "-B", "-c", script, str(jp)],
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertEqual(process.stdout.readline().strip(), "ready")
                with self.assertRaises(subprocess.TimeoutExpired):
                    process.wait(timeout=0.5)
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertIn("acquired", stdout)

    def test_concurrent_creators_do_not_overwrite_one_another(self):
        """Два процесса создают конспект с одним названием: в базе один создаёт, второй получает отказ «уже есть»."""
        with tempfile.TemporaryDirectory() as directory:
            env = shared_store(self, directory)
            jp, _, _ = DB.new_record(self, {"segments": [], "review": []}, directory, "demo")
            cj, cm = conspect.path_for(jp, "demo")
            script = """
import sys
import conspect
import storage
try:
    conspect.save_linked(sys.argv[1], "demo", sys.argv[2])
except storage.Conflict as ex:
    print(ex, file=sys.stderr)
    sys.exit(3 if "already exists" in str(ex) else 4)
"""
            processes = [subprocess.Popen([sys.executable, "-B", "-c", script, str(jp), value],
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                           encoding="utf-8", env=env)
                         for value in ("один", "два")]
            results = [p.communicate(timeout=60) for p in processes]
            self.assertEqual(sorted(p.returncode for p in processes), [0, 3], results)
            saved = recordings.conspect_for_document(jp, "demo")
            self.assertEqual(saved["revision"], 1)
            self.assertIn(saved["payload"]["template"], ("один", "два"))
            self.assertEqual(cj.read_bytes(), saved["json"])
            self.assertEqual(cm.read_bytes(), saved["md"])

    def test_concurrent_transcript_renames_preserve_both_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            env = shared_store(self, directory)
            data = {"duration": "00:03", "speakers": ["А", "Б"],
                    "speaker_labels": ["А", "Б"], "segments": [
                        {"speaker": "А", "label": "А", "start": 0, "end": 1, "text": "альфа"},
                        {"speaker": "Б", "label": "Б", "start": 2, "end": 3, "text": "бета"}]}
            jp, md, _ = DB.new_record(self, data, directory, "demo")
            first_revision = transcript.load(jp)["source_revision"]
            script = """
import sys
import transcript
print('ready', flush=True)
transcript.rename(sys.argv[1], sys.argv[2], {sys.argv[3]: sys.argv[4]})
"""
            with conspect.write_lock(jp):
                processes = [subprocess.Popen([sys.executable, "-B", "-c", script, str(jp), str(md), a, b],
                                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                               encoding="utf-8", env=env)
                             for a, b in (("А", "Анна"), ("Б", "Борис"))]
                for process in processes:
                    self.assertEqual(process.stdout.readline().strip(), "ready")
            results = [process.communicate(timeout=60) for process in processes]
            for process, (_, stderr) in zip(processes, results):
                self.assertEqual(process.returncode, 0, stderr)
            result = transcript.load(jp)                  # запись в базе, не выгрузка
            self.assertEqual([s["speaker"] for s in result["segments"]], ["Анна", "Борис"])
            self.assertEqual(result["source_revision"], first_revision + 2)

    def test_free_answer_planning_keeps_recording_locked(self):
        import freeform
        with tempfile.TemporaryDirectory() as directory:
            jp = Path(directory) / "demo.transcript.json"
            md = Path(directory) / "demo.transcript.md"
            entered, release, acquired = threading.Event(), threading.Event(), threading.Event()
            errors = []

            def plan(*args):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("planning timeout")
                return [], [], {}, []

            def run_plan():
                try:
                    review_pack.apply_free(jp, md, {})
                except Exception as exc:
                    errors.append(exc)

            def contender():
                with conspect.write_lock(jp):
                    acquired.set()

            with patch.object(review_answers, "manifest", return_value={"items": []}), \
                    patch("transcript.load", return_value={"segments": [], "review": []}), \
                    patch.object(freeform, "plan", side_effect=plan):
                first = threading.Thread(target=run_plan)
                first.start()
                try:
                    self.assertTrue(entered.wait(5))
                    second = threading.Thread(target=contender)
                    second.start()
                    self.assertFalse(acquired.wait(0.3))
                finally:
                    release.set()
                    first.join(5)
                second.join(5)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertFalse(errors)
            self.assertTrue(acquired.is_set())


CONSPECT_FILES = (".conspect.pending", ".conspect.json", ".conspect.md")


class ConspectExportRecovery(unittest.TestCase):
    """Прерывание выгрузки пары конспекта из SQLite и восстановление по журналу `.conspect.pending`.

    Ревизия конспекта уже в базе; выгрузка пары (`conspect._write_files_raw`) пишет журнал, затем `.json`, затем `.md`.
    Три замены файлов `conspect*` в выгрузке — 1: журнал, 2: `.json`, 3: `.md`."""

    NAME = "demo"

    def start(self, directory):
        """Запись с готовой выгруженной ревизией 1 и новой ревизией источника, из которой выгрузка соберёт ревизию 2.
        -> (окружение дочерних процессов, jp, cj, cm, старые байты (json, md))."""
        env = shared_store(self, directory)
        jp, _, _ = DB.new_record(self, {"segments": [], "review": []}, directory, "demo")
        conspect.save_linked(jp, self.NAME, "Конспект")
        cj, cm = conspect.path_for(jp, self.NAME)
        old = (cj.read_bytes(), cm.read_bytes())
        DB.put(jp, {"segments": [], "review": [], "speakers": ["Анна"]})
        return env, jp, cj, cm, old

    def fail_replace(self, when):
        """Сбой os.replace на замене файла `conspect*`: when(имя файла, номер замены с 1) -> нужно ли сбоить."""
        real = os.replace
        calls = [0]

        def replace(src, dst):
            name = Path(dst).name
            if name.endswith(CONSPECT_FILES):
                calls[0] += 1
                if when(name, calls[0]):
                    raise OSError("synthetic failure")
            return real(src, dst)

        return patch.object(os, "replace", side_effect=replace)

    @contextmanager
    def export_fails(self):
        """Сбой записи файлов после фиксации ревизии в базе: понятная ошибка программы (NotSynced), причина — OSError.
        Раньше наружу уходил голый OSError; состояние файлов, журнала и базы проверяют сами тесты."""
        with self.assertRaises(documents.NotSynced) as caught:
            yield
        self.assertIsInstance(caught.exception.__cause__, OSError)
        self.assertEqual(caught.exception.status, "error")
        self.assertIn("Свёртка записана в базу, но её файлы не обновлены", str(caught.exception))

    def outbox(self, jp):
        store, _ = recordings.open_for_document(jp)
        try:
            return [(row["revision"], row["state"]) for row in store.db.execute(
                "SELECT revision, state FROM conspect_outbox ORDER BY revision")]
        finally:
            store.close()

    def materialize(self, jp):
        store, binding = recordings.open_for_document(jp)
        try:
            return recordings.materialize_conspects(store, binding["recording_id"])
        finally:
            store.close()

    def saved(self, jp):
        return recordings.conspect_for_document(jp, self.NAME)

    def recover(self, jp):
        with conspect.write_lock(jp):
            return conspect.recover_pending(jp)

    def assert_exported(self, jp, cj, cm, revision):
        """Пара на диске — точная выгрузка текущей ревизии базы, очередь пуста, журнала нет."""
        saved = self.saved(jp)
        self.assertEqual(saved["revision"], revision)
        self.assertEqual((cj.read_bytes(), cm.read_bytes()), (saved["json"], saved["md"]))
        self.assertEqual({state for _, state in self.outbox(jp)}, {"synced"})
        self.assertFalse(conspect._journal_path(jp).exists())

    def test_interrupted_export_is_rolled_back_to_previous_pair(self):
        """Было: откат пары при сбое на 1-й, 2-й, 3-й замене. Теперь после отката новая ревизия остаётся в очереди."""
        for fail_at in (1, 2, 3):
            with self.subTest(fail_at=fail_at), tempfile.TemporaryDirectory() as directory:
                _, jp, cj, cm, old = self.start(directory)
                with self.fail_replace(lambda name, n: n == fail_at), self.export_fails():
                    conspect.rerender(jp, self.NAME)
                new = self.saved(jp)
                self.assertEqual(new["revision"], 2)
                self.assertNotEqual((new["json"], new["md"]), old)
                self.assertEqual(self.outbox(jp), [(1, "synced"), (2, "pending")])
                self.assertEqual(conspect._journal_path(jp).exists(), fail_at != 1)   # 1-я замена — сам журнал
                self.assertEqual(cj.read_bytes(), new["json"] if fail_at == 3 else old[0])   # прерывание достигнуто
                self.assertEqual(cm.read_bytes(), old[1])
                self.assertEqual(self.recover(jp), fail_at != 1)
                self.assertEqual((cj.read_bytes(), cm.read_bytes()), old)
                self.assertFalse(conspect._journal_path(jp).exists())
                self.assertEqual(self.outbox(jp), [(1, "synced"), (2, "pending")])   # ревизия не потеряна
                self.assertEqual(self.materialize(jp), [(new["conspect_id"], 2)])
                self.assert_exported(jp, cj, cm, 2)

    def test_creation_interrupted_after_first_file_is_rolled_back(self):
        """Было: прерванное первое создание пары откатывается, файлов нет. Теперь ревизия 1 остаётся в очереди."""
        for fail_at in (2, 3):
            with self.subTest(fail_at=fail_at), tempfile.TemporaryDirectory() as directory:
                shared_store(self, directory)
                jp, _, _ = DB.new_record(self, {"segments": [], "review": []}, directory, "demo")
                cj, cm = conspect.path_for(jp, self.NAME)
                with self.fail_replace(lambda name, n: n == fail_at), self.export_fails():
                    conspect.save_linked(jp, self.NAME, "Первый текст")
                self.assertTrue(conspect._journal_path(jp).exists())
                self.assertEqual((cj.exists(), cm.exists()), (fail_at == 3, False))   # прерывание достигнуто
                self.assertTrue(self.recover(jp))
                self.assertFalse(cj.exists())
                self.assertFalse(cm.exists())
                self.assertFalse(conspect._journal_path(jp).exists())
                self.assertEqual(list(Path(directory).rglob("*.tmp")), [])
                saved = self.saved(jp)
                self.assertEqual((saved["revision"], saved["payload"]["template"]), (1, "Первый текст"))
                self.assertEqual(self.outbox(jp), [(1, "pending")])
                self.assertEqual(self.materialize(jp), [(saved["conspect_id"], 1)])
                self.assert_exported(jp, cj, cm, 1)

    def test_abrupt_process_exit_during_export_leaves_recoverable_journal(self):
        """Было: os._exit посреди записи `.md` оставляет журнал, восстановление возвращает пару. Теперь — в выгрузке."""
        with tempfile.TemporaryDirectory() as directory:
            env, jp, cj, cm, old = self.start(directory)
            script = """
import os, sys
import conspect
original = conspect._replace_bytes
def interrupt(path, value):
    if str(path).endswith(".conspect.md"):
        os._exit(23)
    original(path, value)
conspect._replace_bytes = interrupt
conspect.rerender(sys.argv[1], "demo")
"""
            result = subprocess.run([sys.executable, "-B", "-c", script, str(jp)], capture_output=True,
                                    timeout=60, env=env, cwd=Path(__file__).resolve().parent.parent)
            self.assertEqual(result.returncode, 23, result.stderr)
            new = self.saved(jp)
            self.assertEqual(new["revision"], 2)       # ревизия записана в базу до выгрузки
            self.assertTrue(conspect._journal_path(jp).exists())
            self.assertEqual((cj.read_bytes(), cm.read_bytes()), (new["json"], old[1]))   # пара наполовину новая
            self.assertTrue(self.recover(jp))
            self.assertEqual((cj.read_bytes(), cm.read_bytes()), old)
            self.assertFalse(conspect._journal_path(jp).exists())
            self.assertEqual(self.outbox(jp), [(1, "synced"), (2, "pending")])
            self.assertEqual(self.materialize(jp), [(new["conspect_id"], 2)])
            self.assert_exported(jp, cj, cm, 2)

    def test_external_change_blocks_recovery_without_modifying_files(self):
        """Было: правка файла пары между сбоем и восстановлением — отказ, файлы и журнал не тронуты. Теперь — и для
        следующих выгрузок: они не дописывают новую ревизию поверх чужой правки."""
        for edited in ("json", "md"):
            with self.subTest(edited=edited), tempfile.TemporaryDirectory() as directory:
                _, jp, cj, cm, old = self.start(directory)
                with self.fail_replace(lambda name, n: n == 3), self.export_fails():
                    conspect.rerender(jp, self.NAME)
                path = {"json": cj, "md": cm}[edited]
                path.write_bytes(b"external-edit")
                snapshot = (cj.read_bytes(), cm.read_bytes())
                journal = conspect._journal_path(jp)
                journal_bytes = journal.read_bytes()
                for attempt in (self.recover, self.materialize, lambda path: conspect.rerender(path, self.NAME)):
                    with self.assertRaisesRegex(ValueError, "изменились после сбоя"):
                        attempt(jp)
                    self.assertEqual((cj.read_bytes(), cm.read_bytes()), snapshot)
                    self.assertEqual(journal.read_bytes(), journal_bytes)
                self.assertEqual(path.read_bytes(), b"external-edit")
                self.assertEqual(self.outbox(jp)[0], (1, "synced"))
                self.assertEqual(self.outbox(jp)[-1], (self.saved(jp)["revision"], "pending"))

    def test_interrupted_recovery_is_idempotent(self):
        """Было: сбой самого отката оставляет журнал, повторный откат возвращает пару. Теперь выгрузка дописывается."""
        with tempfile.TemporaryDirectory() as directory:
            _, jp, cj, cm, old = self.start(directory)
            with self.fail_replace(lambda name, n: n == 3), self.export_fails():
                conspect.rerender(jp, self.NAME)
            with self.fail_replace(lambda name, n: name.endswith(".conspect.md")), self.assertRaises(OSError):
                self.recover(jp)
            self.assertTrue(conspect._journal_path(jp).exists())
            self.assertEqual((cj.read_bytes(), cm.read_bytes()), old)   # .json уже возвращён, .md не менялся
            with self.fail_replace(lambda name, n: name.endswith(".conspect.md")), self.assertRaises(OSError):
                self.materialize(jp)                # выгрузка начинается с отката: сбой отката не пишет новое
            self.assertEqual((cj.read_bytes(), cm.read_bytes()), old)
            self.assertTrue(self.recover(jp))
            self.assertEqual((cj.read_bytes(), cm.read_bytes()), old)
            self.assertFalse(conspect._journal_path(jp).exists())
            self.assertFalse(self.recover(jp))          # повторять нечего
            self.assertEqual(self.materialize(jp), [(self.saved(jp)["conspect_id"], 2)])
            self.assert_exported(jp, cj, cm, 2)

    def test_next_export_recovers_before_writing(self):
        """Было: следующая публичная запись сперва откатывает прерванную. Теперь — следующая пересборка конспекта."""
        with tempfile.TemporaryDirectory() as directory:
            _, jp, cj, cm, old = self.start(directory)
            with self.fail_replace(lambda name, n: n == 3), self.export_fails():
                conspect.rerender(jp, self.NAME)
            self.assertTrue(conspect._journal_path(jp).exists())
            events = []
            real_recover, real_write = conspect.recover_pending, conspect._write_files_raw

            def recover(path):
                events.append(("recover", (cj.read_bytes(), cm.read_bytes()) == old))
                result = real_recover(path)
                events.append(("recovered", result))
                return result

            def write(*args, **kwargs):
                events.append(("write", conspect._journal_path(jp).exists()))
                return real_write(*args, **kwargs)

            with patch.object(conspect, "recover_pending", side_effect=recover), \
                    patch.object(conspect, "_write_files_raw", side_effect=write):
                conspect.rerender(jp, self.NAME)
            self.assertEqual(events[:2], [("recover", False), ("recovered", True)])   # пара была наполовину новой
            self.assertTrue(all(kind != "write" or journal is False for kind, journal in events))
            self.assertIn("write", [kind for kind, _ in events])
            self.assert_exported(jp, cj, cm, self.saved(jp)["revision"])
            self.assertEqual(self.outbox(jp)[0], (1, "synced"))

    def test_next_save_after_interrupted_creation_recovers_then_refuses_second_text(self):
        """Было: после прерванного первого создания следующая запись создаёт пару с новым текстом. Теперь иначе:
        первый текст уже ревизия 1 в базе, второй `save_linked` откатывает обломок, но отказывает («уже есть»);
        пару с первым текстом дописывает выгрузка."""
        with tempfile.TemporaryDirectory() as directory:
            shared_store(self, directory)
            jp, _, _ = DB.new_record(self, {"segments": [], "review": []}, directory, "demo")
            cj, cm = conspect.path_for(jp, self.NAME)
            with self.fail_replace(lambda name, n: n == 3), self.export_fails():
                conspect.save_linked(jp, self.NAME, "Первый текст")
            self.assertTrue(conspect._journal_path(jp).exists())
            self.assertTrue(cj.exists())
            with self.assertRaisesRegex(storage.Conflict, "already exists"):
                conspect.save_linked(jp, self.NAME, "Второй текст")
            self.assertFalse(conspect._journal_path(jp).exists())     # откат был до отказа
            self.assertFalse(cj.exists())
            self.assertFalse(cm.exists())
            saved = self.saved(jp)
            self.assertEqual((saved["revision"], saved["payload"]["template"]), (1, "Первый текст"))
            self.assertEqual(self.outbox(jp), [(1, "pending")])
            self.assertEqual(self.materialize(jp), [(saved["conspect_id"], 1)])
            self.assert_exported(jp, cj, cm, 1)
            self.assertTrue(cm.read_text(encoding="utf-8").endswith("\n\nПервый текст"))
