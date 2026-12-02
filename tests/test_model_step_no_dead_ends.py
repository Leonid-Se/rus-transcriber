"""Модельный шаг свёртки: нет тупиков и ложного «готово» (РАР-7, этап 7.1). Синтетика, sqlite."""
import json
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import conspect
import llm_provider
import model_tasks
import recordings
import storage
import workflow


class ModelStepNoDeadEndsTests(unittest.TestCase):
    def setUp(self):
        # Договор версий 1–3 (ответ — перечень слов, блоки по 500 слов): так доделываются задания,
        # сохранённые до этапа 7.4. Договор версии 4 проверяет tests/test_sections_contract.py.
        patcher = mock.patch.object(model_tasks, "CURRENT_VERSION", 3)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = Path(tempfile.mkdtemp(prefix="model-step-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.source = self.root / "synthetic.wav"
        self.source.write_bytes(b"synthetic")
        self.store = storage.initialize(self.root / "state.sqlite3", initial_display_name="Тест")
        self.addCleanup(self.store.close)
        self.calls = 0

    def prepare_request(self, count=3):
        request = workflow.create(self.store, self.source, {"require_conspect": True, "allow_cloud_model": True})
        workflow.claim_start(self.store, request)
        layout = recordings.document_layout(self.source, "")
        layout["root"].mkdir()
        root_id, paths = recordings.prepare_new_layout(self.store, layout["root"], layout["paths"])
        recording_id = str(uuid.uuid4())
        data = {"file": str(self.source), "duration": "00:00:01", "speakers": ["Спикер 1"],
                "quality": {}, "review": [], "review_done": False,
                "segments": [{"start": 0, "end": count, "speaker": "Спикер 1",
                              "words": [{"w": f"w{i}", "s": i, "e": i + 1} for i in range(count)]}]}
        recordings.commit_worker_result(
            self.store, data, self.source, root_id, recordings.operation_context(self.store, "model"),
            recording_id=recording_id, operation_id=str(uuid.uuid4()),
            generated_at="2026-01-01T00:00:00Z", document_paths=paths)
        recordings.materialize_recording(self.store, recording_id)
        with self.store._transaction():
            self.store.db.execute("UPDATE workflow_requests SET recording_id=?, state='processed' WHERE request_id=?",
                                  (recording_id, request))
        return request

    def client(self, before_answer=None):
        """Подмена сети: отвечает одним разделом на весь блок; before_answer — что случается во время вызова."""
        test = self

        class Client:
            def __enter__(self): return self
            def __exit__(self, *args): return False

            def generate(self, task, **_kwargs):
                test.calls += 1
                if before_answer:
                    before_answer()
                return {"source_revision": task["source_revision"], "sections": [{
                    "text": "Итог блока.", "evidence": [word["word_id"] for word in task["words"]]}]}, "{}"
        return Client

    def change_review(self, request):
        """Изменить содержание, которое видит модель: новое открытое сомнение на первом слове.

        Один номер ревизии (показ карточки) свёртку устаревшей не делает — см. test_conspect_content_staleness."""
        recording = workflow.get(self.store, request)["recording_id"]
        current = self.store.get_current(recording)
        review = json.loads(json.dumps(current["review"]["payload"]))
        word = current["transcript"]["payload"]["segments"][0]["words"][0]["word_id"]
        review["review"] = review.get("review", []) + [
            {"id": str(uuid.uuid4()), "status": "open", "word_ids": [word], "t1": 0, "t2": 1}]
        binding = recordings.document_binding(self.store, recording)
        self.store.commit_change_with_document(
            recording, {"source_revision": current["transcript"]["revision"],
                        "review_revision": current["review"]["revision"]},
            str(uuid.uuid4()), recordings.operation_context(self.store, "human"),
            review=review, root_id=binding["root_id"],
            generated_at="2026-01-01T00:00:01Z")

    def execute(self, request, before_answer=None, **kwargs):
        with mock.patch("llm_provider.OpenCodeTextClient", self.client(before_answer)):
            return workflow.execute_model(self.store, request, **kwargs)

    def conspect_md(self, request):
        recording = workflow.get(self.store, request)["recording_id"]
        row = self.store.db.execute(
            "SELECT r.path, f.relative_path FROM conspect_file_locations f JOIN allowed_roots r USING(root_id) "
            "JOIN conspects c USING(conspect_id) WHERE c.recording_id=? AND f.kind='md'", (recording,)).fetchone()
        return Path(row["path"]) / row["relative_path"]

    # 1. Содержание (сомнения) изменилось во время вызова: продолжить нельзя, но можно начать заново.
    def test_review_changed_during_call_can_be_restarted(self):
        request = self.prepare_request()
        with self.assertRaises(llm_provider.ProviderError) as error:
            self.execute(request, before_answer=lambda: self.change_review(request))
        self.assertEqual(error.exception.code, "revision_changed")
        self.assertIn("restart", str(error.exception))
        self.assertEqual(workflow.get(self.store, request)["state"], "failed")
        with self.assertRaisesRegex(storage.Conflict, "restart"):
            self.execute(request, retry_failed=True)
        calls = self.calls
        result = self.execute(request, restart=True)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(self.calls, calls + 1)
        self.assertEqual(len(self.store.list_conspects(workflow.get(self.store, request)["recording_id"])), 1)

    def test_failed_step_can_be_restarted_through_the_agent_task(self):
        request = self.prepare_request()
        with self.assertRaises(llm_provider.ProviderError):
            self.execute(request, before_answer=lambda: self.change_review(request))
        task = workflow.prepare_model_task(self.store, request, restart=True)
        self.assertEqual(workflow.get(self.store, request)["state"], "waiting_model")
        answer = {"source_revision": task["source_revision"], "sections": [{
            "text": "Итог.", "evidence": [word["word_id"] for word in task["words"]]}]}
        workflow.accept_model_result(self.store, request, answer)
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")

    # 2. Предел размера: отказ до вызова, состояние не меняется, выходы названы.
    def test_limit_refuses_before_any_change_and_names_exits(self):
        request = self.prepare_request(count=6)
        with mock.patch("llm_provider.MAX_WORDS", 5):
            for _ in range(2):
                with self.assertRaises(llm_provider.ProviderError) as error:
                    self.execute(request)
                self.assertEqual(error.exception.code, "limit")
                self.assertEqual(workflow.get(self.store, request)["state"], "processed")
        self.assertEqual(self.calls, 0)
        self.assertIn("workflow_model_task", str(error.exception))
        self.assertIn("workflow_model_result", str(error.exception))
        self.assertIn("workflow_change_policy", str(error.exception))
        part = workflow.model_part(self.store, request, 0)          # выход через ИИ-агента открыт
        self.assertEqual(len(part["task"]["words"]), 6)

    # 3. Все блоки сохранены, итога нет: повтор собирает итог без вызова облака.
    def test_saved_blocks_without_result_are_assembled_without_cloud(self):
        request = self.prepare_request(count=501)
        task = workflow.prepare_model_task(self.store, request)
        for index in range(2):
            part = workflow.model_part(self.store, request, index)
            answer = {"source_revision": task["source_revision"], "sections": [{
                "text": "Блок.", "evidence": [word["word_id"] for word in part["task"]["words"]]}]}
            if index == 1:
                with mock.patch("workflow.accept_model_result", side_effect=OSError("synthetic")):
                    with self.assertRaises(OSError):
                        workflow.accept_model_part(self.store, request, index, answer)
            else:
                workflow.accept_model_part(self.store, request, index, answer)
        self.assertEqual(workflow.get(self.store, request)["state"], "waiting_model")
        result = self.execute(request)
        self.assertEqual((result["state"], result["completed_parts"], result["part_count"]), ("completed", 2, 2))
        self.assertEqual(self.calls, 0)
        self.assertEqual(len(self.store.list_conspects(workflow.get(self.store, request)["recording_id"])), 1)

    def answer_parts(self, request, task, count=2):
        result = None
        for index in range(count):
            part = workflow.model_part(self.store, request, index)
            result = workflow.accept_model_part(self.store, request, index, {
                "source_revision": task["source_revision"], "sections": [{
                    "text": "Блок.", "evidence": [word["word_id"] for word in part["task"]["words"]]}]})
        return result

    def model_runs(self, request):
        return [tuple(row) for row in self.store.db.execute(
            "SELECT r.state, s.state FROM workflow_runs r JOIN workflow_steps s USING(run_id) "
            "WHERE r.request_id=? AND r.kind='model' ORDER BY r.created_at, r.rowid", (request,))]

    # Перезапуск из ожидания: прежний ожидающий запуск закрывается, новый принимает блоки и итог.
    def test_restart_while_waiting_accepts_parts_and_result(self):
        request = self.prepare_request(count=501)
        workflow.prepare_model_task(self.store, request)
        task = workflow.prepare_model_task(self.store, request, restart=True)
        result = self.answer_parts(request, task)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")
        self.assertEqual(self.model_runs(request), [("superseded", "superseded"), ("completed", "completed")])

    def test_restart_while_waiting_through_execute_model(self):
        request = self.prepare_request(count=501)
        task = workflow.prepare_model_task(self.store, request)
        part = workflow.model_part(self.store, request, 0)
        workflow.accept_model_part(self.store, request, 0, {
            "source_revision": task["source_revision"], "sections": [{
                "text": "Блок.", "evidence": [word["word_id"] for word in part["task"]["words"]]}]})
        result = self.execute(request, restart=True)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(self.calls, 2)                 # начать заново — блоки прежнего запуска не берутся
        self.assertEqual(self.model_runs(request), [("superseded", "superseded"), ("completed", "completed")])

    # Начать заново, пока идёт облачный вызов прежнего запуска: его поздний ответ или ошибка
    # не попадают в новый запуск.
    def restart_during_call(self, request):
        workflow.prepare_model_task(self.store, request, restart=True)

    def assert_new_run_untouched(self, request):
        self.assertEqual(workflow.get(self.store, request)["state"], "waiting_model")
        self.assertEqual(self.model_runs(request), [("superseded", "superseded"), ("waiting_model", "waiting_model")])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM workflow_model_parts WHERE request_id=?",
                                               (request,)).fetchone()[0], 0)

    def test_late_answer_of_replaced_run_is_not_saved_into_new_run(self):
        request = self.prepare_request()
        with self.assertRaises(llm_provider.ProviderError) as error:
            self.execute(request, before_answer=lambda: self.restart_during_call(request))
        self.assertIn("заново", str(error.exception))
        self.assert_new_run_untouched(request)

    def test_late_error_of_replaced_run_does_not_fail_new_run(self):
        request = self.prepare_request()
        test = self

        class Client:
            def __enter__(self): return self
            def __exit__(self, *args): return False

            def generate(self, task, **_kwargs):
                test.restart_during_call(request)
                raise llm_provider.ProviderError("timeout", "synthetic: нет ответа")
        with mock.patch("llm_provider.OpenCodeTextClient", Client):
            with self.assertRaises(llm_provider.ProviderError):
                workflow.execute_model(self.store, request)
        self.assert_new_run_untouched(request)

    # Содержание сменилось, пока задание ждало: без явного «начать заново» задание не переписывается.
    def saved_task(self, request):
        return self.store.db.execute("SELECT model_task_json FROM workflow_requests WHERE request_id=?",
                                     (request,)).fetchone()[0]

    def test_changed_content_while_waiting_is_not_continued_without_restart(self):
        request = self.prepare_request()
        workflow.prepare_model_task(self.store, request)
        before = self.saved_task(request)
        self.change_review(request)
        with self.assertRaises(llm_provider.ProviderError) as error:
            self.execute(request)
        self.assertEqual(error.exception.code, "revision_changed")
        self.assertIn("restart", str(error.exception))
        with self.assertRaisesRegex(storage.Conflict, "restart"):
            self.execute(request, retry_failed=True)
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.saved_task(request), before)
        self.assertEqual(self.execute(request, restart=True)["state"], "completed")
        self.assertEqual(self.calls, 1)

    def test_agent_part_and_task_refuse_changed_content_without_restart(self):
        request = self.prepare_request()
        workflow.prepare_model_task(self.store, request)
        before = self.saved_task(request)
        self.change_review(request)
        with self.assertRaisesRegex(storage.Conflict, "restart"):
            workflow.model_part(self.store, request, 0)
        with self.assertRaisesRegex(storage.Conflict, "restart"):
            workflow.prepare_model_task(self.store, request)
        self.assertEqual(self.saved_task(request), before)
        self.assertEqual(workflow.get(self.store, request)["state"], "waiting_model")
        workflow.prepare_model_task(self.store, request, restart=True)
        self.assertNotEqual(self.saved_task(request), before)

    # Все блоки сохранены: итог собирается без создания клиента облака.
    def test_saved_blocks_are_assembled_without_creating_client(self):
        request = self.prepare_request(count=501)
        task = workflow.prepare_model_task(self.store, request)
        with mock.patch("workflow.accept_model_result", side_effect=OSError("synthetic")):
            with self.assertRaises(OSError):
                self.answer_parts(request, task)
        self.assertEqual(workflow.get(self.store, request)["state"], "waiting_model")
        broken = mock.Mock(side_effect=llm_provider.ProviderError("unavailable", "synthetic: клиента нет"))
        with mock.patch("llm_provider.OpenCodeTextClient", broken):
            result = workflow.execute_model(self.store, request)
        self.assertEqual(result["state"], "completed")
        broken.assert_not_called()

    def test_completed_parts_counts_saved_blocks_on_failure(self):
        request = self.prepare_request(count=501)
        task = workflow.prepare_model_task(self.store, request)

        def fail_second():
            if self.calls == 2:
                raise llm_provider.ProviderError("offline", "синтетический обрыв")
        with self.assertRaises(llm_provider.ProviderError) as error:
            self.execute(request, before_answer=fail_second)
        self.assertEqual(error.exception.code, "offline")
        self.assertIn("синтетический обрыв", str(error.exception))
        self.assertIn("сохранено блоков 1 из 2", str(error.exception))      # видит вызывающий
        self.assertIn("retry_failed", str(error.exception))
        status = workflow.get(self.store, request)
        self.assertEqual(status["state"], "failed")
        failed = [json.loads(step["result_json"]) for step in status["steps"]
                  if step["state"] == "failed" and step["result_json"]]
        self.assertIn("сохранено блоков 1 из 2", failed[-1]["message"])    # это показывает workflow_status
        task_hash = storage._hash({"task": task, "run_id": status["model_run_id"]})
        self.assertEqual(workflow.saved_part_count(self.store, request_id=request, task_hash=task_hash), 1)
        result = self.execute(request, retry_failed=True)                  # продолжение с места остановки
        self.assertEqual((result["state"], result["completed_parts"]), ("completed", 2))

    # 4. Чтение задания у готовой свёртки ничего не меняет.
    def test_reading_task_of_completed_conspect_changes_nothing(self):
        request = self.prepare_request()
        self.execute(request)
        before = workflow.get(self.store, request)
        task = workflow.prepare_model_task(self.store, request)
        after = workflow.get(self.store, request)
        self.assertEqual(task, before["model_task"])
        self.assertEqual((after["state"], after["model_result"], after["model_run_id"]),
                         ("completed", before["model_result"], before["model_run_id"]))

    # 5. Файл свёртки изменён вне программы — отказ до вызова облака.
    def test_changed_conspect_file_refuses_before_cloud(self):
        request = self.prepare_request()
        self.execute(request)
        path = self.conspect_md(request)
        path.write_text("моя правка\n", encoding="utf-8")
        calls = self.calls
        with self.assertRaises(llm_provider.ProviderError) as error:
            self.execute(request, restart=True)
        self.assertEqual(error.exception.code, "conspect_file_changed")
        self.assertIn(path.name, str(error.exception))
        self.assertEqual(self.calls, calls)
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")
        self.assertEqual(path.read_text(encoding="utf-8"), "моя правка\n")

    def test_files_not_written_is_not_reported_as_done(self):
        request = self.prepare_request()
        with mock.patch("recordings.materialize_conspects", return_value=[]):
            with self.assertRaises(llm_provider.ProviderError) as error:
                self.execute(request)
        self.assertEqual(error.exception.code, "files_not_written")
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")
        calls = self.calls
        with mock.patch("recordings.materialize_conspects", return_value=[]):
            with self.assertRaises(llm_provider.ProviderError):
                self.execute(request)
        result = self.execute(request)           # повтор доводит до итога: файлы записаны, облака нет
        self.assertEqual(result["state"], "completed")
        self.assertEqual(self.calls, calls)
        self.assertTrue(self.conspect_md(request).is_file())

    def test_first_execution_reports_journal_stop_after_saving_model_result(self):
        request = self.prepare_request()
        recording = workflow.get(self.store, request)["recording_id"]
        binding = recordings.document_binding(self.store, recording)
        journal = conspect._journal_path(Path(binding["root"]) / binding["paths"]["json"])

        with self.assertRaises(llm_provider.ProviderError) as error:
            self.execute(request, before_answer=lambda: journal.write_bytes(b"{broken"))

        self.assertEqual(error.exception.code, "files_not_written")
        self.assertIn("нужно ручное восстановление", str(error.exception))
        self.assertIn("Выгрузка сохранённой свёртки не требует нового вызова модели", str(error.exception))
        self.assertEqual(self.calls, 1)
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")
        self.assertEqual(len(self.store.list_conspects(recording)), 1)
        self.assertEqual(journal.read_bytes(), b"{broken")

    def test_completed_workflow_preserves_journal_stop_reason_without_calling_model(self):
        request = self.prepare_request()
        self.assertEqual(self.execute(request)["state"], "completed")
        calls = self.calls
        before = workflow.get(self.store, request)
        binding = recordings.document_binding(self.store, before["recording_id"])
        journal = conspect._journal_path(Path(binding["root"]) / binding["paths"]["json"])
        journal.write_bytes(b"{broken")
        markdown = self.conspect_md(request)
        pair = {path: path.read_bytes() for path in (markdown, markdown.with_suffix(".json"))}

        with self.assertRaises(llm_provider.ProviderError) as error:
            self.execute(request)

        self.assertEqual(error.exception.code, "files_not_written")
        self.assertIn("нужно ручное восстановление", str(error.exception))
        self.assertIn("на экране конфликтов такого случая нет", str(error.exception))
        self.assertIn("Выгрузка сохранённой свёртки не требует нового вызова модели", str(error.exception))
        self.assertEqual(self.calls, calls)
        self.assertEqual(workflow.get(self.store, request), before)
        self.assertEqual(journal.read_bytes(), b"{broken")
        self.assertEqual({path: path.read_bytes() for path in pair}, pair)

    def test_restart_and_retry_together_are_refused(self):
        request = self.prepare_request()
        with self.assertRaises(ValueError):
            self.execute(request, retry_failed=True, restart=True)
        self.assertEqual(self.calls, 0)


if __name__ == "__main__":
    unittest.main()
