import asyncio
import datetime
import json
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import core
import db_record  # noqa: E402
import documents
import model_tasks
import recordings
import storage
import workflow
import worker


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        # Договор версий 1–3 (ответ — перечень слов, блоки по 500 слов): так доделываются задания,
        # сохранённые до этапа 7.4. Договор версии 4 проверяет tests/test_sections_contract.py.
        patcher = mock.patch.object(model_tasks, "CURRENT_VERSION", 3)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = Path(tempfile.mkdtemp(prefix="p3-workflow-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.source = self.root / "synthetic.wav"
        self.source.write_bytes(b"synthetic")
        self.store = storage.initialize(self.root / "state.sqlite3", initial_display_name="Тест")

    def tearDown(self):
        self.store.close()

    def make_recording(self, count=1, review=None, segments=None, speaker_names=None, vocab_path=None):
        layout = recordings.document_layout(self.source, "")
        layout["root"].mkdir()
        root_id, paths = recordings.prepare_new_layout(self.store, layout["root"], layout["paths"])
        ident = str(uuid.uuid4())
        data = {"file": str(self.source), "duration": "00:00:01", "speakers": ["Спикер 1"],
                "quality": {}, "review": review or [], "review_done": False,
                "segments": segments or [{"start": 0, "end": count, "speaker": "Спикер 1",
                                          "words": [{"w": "слово", "s": i, "e": i + 1} for i in range(count)]}]}
        if vocab_path is not None:
            data["group"] = "demo"
            data["quality"]["vocab"] = str(vocab_path)
        if speaker_names:
            data["speaker_names"] = speaker_names
        recordings.commit_worker_result(
            self.store, db_record.with_place_uids(data), self.source, root_id, recordings.operation_context(self.store, "model"),
            recording_id=ident, operation_id=str(uuid.uuid4()),
            generated_at="2026-01-01T00:00:00Z", document_paths=paths)
        recordings.materialize_recording(self.store, ident)
        return ident

    def attach_recording(self, request, recording):
        with self.store._transaction():
            self.store.db.execute("UPDATE workflow_requests SET recording_id=? WHERE request_id=?",
                                  (recording, request))

    def test_request_survives_reopen_and_start_is_only_claimed_once(self):
        ident = workflow.create(self.store, self.source)
        job = workflow.claim_start(self.store, ident)
        with self.assertRaises(storage.Conflict):
            workflow.claim_start(self.store, ident)
        self.store.close()
        self.store = storage.open_store(self.root / "state.sqlite3")
        self.assertEqual(workflow.get(self.store, ident)["job_id"], job)
        # Без файла статуса и до срока подтверждения запуска (БД-10) состояние прежнее: «starting».
        # Раньше этот ассерт не зависел от времени; теперь он сохранён только для запроса моложе срока,
        # а запрос старше срока без статуса задачи — «interrupted» (см. test_launch_without_status_*).
        self.assertEqual(workflow.observe(self.store, ident, None)["state"], "starting")

    def age_request(self, request, seconds):
        """Сдвинуть `updated_at` запроса в прошлое: так выглядит запрос, запущенный `seconds` секунд назад."""
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)).isoformat()
        with self.store._transaction():
            self.store.db.execute("UPDATE workflow_requests SET updated_at=? WHERE request_id=?", (old, request))

    def test_launch_without_status_is_interrupted_after_timeout_without_restart(self):
        request = workflow.create(self.store, self.source)
        job = workflow.claim_start(self.store, request)
        self.age_request(request, workflow.LAUNCH_CONFIRM_SEC - 60)
        self.assertEqual(workflow.observe(self.store, request, None)["state"], "starting")   # ещё рано
        self.assertIsNone(workflow.get(self.store, request)["launch_note"])
        self.age_request(request, workflow.LAUNCH_CONFIRM_SEC + 60)
        observed = workflow.observe(self.store, request, None)
        self.assertEqual(observed["state"], "interrupted")
        self.assertEqual(observed["job_id"], job)
        self.assertIn("не подтвердился", observed["launch_note"])
        self.assertEqual({item["state"] for item in observed["runs"] if item["kind"] == "asr"}, {"interrupted"})
        self.assertEqual({item["state"] for item in observed["steps"]}, {"interrupted"})
        # Повторного запуска нет: резерв job ID не выдаётся второй раз, наблюдение состояние не меняет.
        with self.assertRaises(storage.Conflict):
            workflow.claim_start(self.store, request)
        self.assertEqual(workflow.observe(self.store, request, None)["state"], "interrupted")
        self.assertEqual(workflow.get(self.store, request)["job_id"], job)

    def test_launch_with_status_is_not_interrupted_by_timeout(self):
        request = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request)
        self.age_request(request, workflow.LAUNCH_CONFIRM_SEC * 4)
        self.assertEqual(workflow.observe(self.store, request, {"state": "queued"})["state"], "running")

    def test_late_status_after_interrupted_launch_still_recovers(self):
        # Если worker всё же запустился после срока, его результат принимается как раньше (interrupted разрешён).
        request = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request)
        self.age_request(request, workflow.LAUNCH_CONFIRM_SEC + 60)
        self.assertEqual(workflow.observe(self.store, request, None)["state"], "interrupted")
        self.assertEqual(workflow.observe(self.store, request, {"state": "running"})["state"], "running")

    def test_timeout_does_not_touch_request_changed_meanwhile(self):
        request = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request)
        self.age_request(request, workflow.LAUNCH_CONFIRM_SEC + 60)
        stale = workflow.get(self.store, request)
        workflow.observe(self.store, request, {"state": "running"})     # другой процесс увидел статус первым
        result = workflow._interrupt_unconfirmed_launch(self.store, stale)
        self.assertEqual(result["state"], "running")

    def test_queued_request_without_launch_is_not_interrupted(self):
        request = workflow.create(self.store, self.source)
        self.age_request(request, workflow.LAUNCH_CONFIRM_SEC * 4)
        self.assertEqual(workflow.observe(self.store, request, None)["state"], "queued")

    def test_model_result_materializes_and_replay_does_not_duplicate(self):
        request = workflow.create(self.store, self.source, {"require_conspect": True})
        workflow.claim_start(self.store, request)
        recording = self.make_recording()
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        task = workflow.prepare_model_task(self.store, request)
        self.assertEqual(task["words"][0]["text"], "слово")
        answer = {"source_revision": task["source_revision"],
                  "sections": [{"text": "Обсуждалась тема.", "evidence": [task["words"][0]["word_id"]]}]}
        first = workflow.accept_model_result(self.store, request, answer)
        again = workflow.accept_model_result(self.store, request, answer)
        self.assertEqual(first, again)
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")
        self.assertEqual(len(self.store.list_conspects(recording)), 1)
        self.assertEqual(workflow.prepare_model_task(self.store, request), task)   # чтение ничего не меняет
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")
        workflow.prepare_model_task(self.store, request, restart=True)             # новое поколение — явно
        workflow.accept_model_result(self.store, request, answer)
        self.assertEqual(self.store.list_conspects(recording)[0]["revision"], 2)
        runs = workflow.get(self.store, request)["runs"]
        self.assertEqual(len([run for run in runs if run["kind"] == "model"]), 2)

    def test_unlinked_quote_is_accepted_with_a_mark(self):
        # Цитаты по одной (РАР-7, 7.5): не найденная цитата не отклоняет ответ — она печатается без кавычек
        # с пометкой. До 7.5 такой ответ отклонялся (для заданий версии 1 это осталось: см.
        # tests/test_quotes_one_by_one.py).
        request = workflow.create(self.store, self.source, {"require_conspect": True})
        workflow.claim_start(self.store, request)
        recording = self.make_recording()
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        task = workflow.prepare_model_task(self.store, request)
        answer = {"source_revision": task["source_revision"],
                  "sections": [{"text": "«совершенно другое»", "evidence": [task["words"][0]["word_id"]]}]}
        workflow.accept_model_result(self.store, request, answer)
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")
        payload, md = self.conspect_files(recording)
        self.assertEqual(payload["quotes"], {})
        self.assertIn("совершенно другое (не найдено в стенограмме)", md)
        self.assertNotIn("«", md)

    def test_committed_worker_output_recovers_without_rerunning_worker(self):
        request = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request)
        recording = self.make_recording()
        self.attach_recording(request, recording)
        self.assertEqual(workflow.observe(
            self.store, request, {"state": "error", "recording_id": recording})["state"], "processed")
        with self.assertRaises(storage.Conflict):
            workflow.claim_start(self.store, request)

    def test_captured_name_survives_rename(self):
        request = workflow.create(self.store, self.source)
        identity = self.store.current_identity()
        self.store.rename_user(identity["user_id"], "Новое имя")
        context = workflow.get(self.store, request)["context"]
        self.assertEqual(context["initiated_by"]["user_name_snapshot"], "Тест")
        self.assertEqual(context["actor_kind"], "model")

    def test_policy_revision_preserves_history_and_rejects_stale_change(self):
        request = workflow.create(self.store, self.source, {"goal": "Первая цель"})
        self.assertEqual(workflow.change_policy(self.store, request, {"goal": "Другая цель"}, 1), 2)
        with self.assertRaises(storage.Conflict):
            workflow.change_policy(self.store, request, {}, 1)
        saved = workflow.get(self.store, request)
        self.assertEqual([p["policy"]["goal"] for p in saved["policy_history"]],
                         ["Первая цель", "Другая цель"])

    def test_cloud_denial_cannot_be_reversed_on_existing_request(self):
        request = workflow.create(self.store, self.source, {"allow_cloud_model": False})
        with self.assertRaisesRegex(storage.Conflict, "создайте новый запрос"):
            workflow.change_policy(self.store, request, {"allow_cloud_model": True}, 1)
        saved = workflow.get(self.store, request)
        self.assertFalse(saved["policy"]["allow_cloud_model"])
        self.assertEqual(saved["policy_revision"], 1)

    def test_model_commit_survives_materialization_failure(self):
        request = workflow.create(self.store, self.source, {"require_conspect": True})
        workflow.claim_start(self.store, request)
        recording = self.make_recording()
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        task = workflow.prepare_model_task(self.store, request)
        answer = {"source_revision": task["source_revision"],
                  "sections": [{"text": "Краткий итог.", "evidence": [task["words"][0]["word_id"]]}]}
        with mock.patch("recordings.materialize_conspects", side_effect=OSError("synthetic failure")):
            with self.assertRaises(documents.NotSynced) as caught:     # понятная ошибка программы, не голый OSError
                workflow.accept_model_result(self.store, request, answer)
        self.assertIsInstance(caught.exception.__cause__, OSError)
        self.assertIn("Свёртка записана в базу, но её файлы не обновлены", str(caught.exception))
        self.assertEqual(workflow.get(self.store, request)["state"], "completed")
        workflow.accept_model_result(self.store, request, answer)
        self.assertEqual(len(self.store.list_conspects(recording)), 1)

    def test_stale_review_rejects_model_part_without_using_repair_budget(self):
        request = workflow.create(self.store, self.source, {"require_conspect": True})
        workflow.claim_start(self.store, request)
        recording = self.make_recording()
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        part = workflow.model_part(self.store, request, 0)
        current = self.store.get_current(recording)
        binding = recordings.document_binding(self.store, recording)
        # Устаревает содержание (новое открытое сомнение), а не только номер ревизии разбора.
        review = json.loads(json.dumps(current["review"]["payload"]))
        review["review"] = review.get("review", []) + [
            {"id": str(uuid.uuid4()), "status": "open", "word_ids": [part["task"]["words"][0]["word_id"]],
             "t1": 0, "t2": 1}]
        self.store.commit_change_with_document(
            recording, {"source_revision": current["transcript"]["revision"],
                        "review_revision": current["review"]["revision"]},
            str(uuid.uuid4()), recordings.operation_context(self.store, "human"),
            review=review, root_id=binding["root_id"],
            generated_at="2026-01-01T00:00:01Z")
        answer = {"source_revision": part["task"]["source_revision"], "sections": [{
            "text": "Итог.", "evidence": [part["task"]["words"][0]["word_id"]]}]}
        with self.assertRaises(storage.Conflict):
            workflow.accept_model_part(self.store, request, 0, answer)
        self.assertEqual(workflow.get(self.store, request)["model_attempts"], 0)

    def test_core_exposes_readiness_and_preserves_context_at_launch(self):
        self.store.close()
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
             mock.patch("core.start_transcription", return_value={"job_id": "stub"}) as launch:
            started = core.start_workflow(self.source, {"require_conspect": True})
            self.assertFalse(launch.call_args.kwargs["voices"])
            self.assertEqual(launch.call_args.kwargs["workflow_context"]["initiated_by"]["user_name_snapshot"], "Тест")
            with mock.patch("core.job_status", return_value={"state": "running"}):
                result = core.workflow_status(started["request_id"])
            self.assertEqual(result["readiness"]["deliverable"], "blocked")
            self.assertEqual(result["readiness"]["execution"], "running")
        self.store = storage.open_store(dbpath)
        saved = workflow.get(self.store, started["request_id"])
        self.assertEqual(saved["assessment_history"][0]["assessment"]["policy_revision"], 1)

    def test_spawn_failure_keeps_request_runs_and_steps_interrupted(self):
        self.store.close()
        dbpath = self.root / "state.sqlite3"
        self.store = storage.open_store(dbpath)
        jobs = self.root / "jobs"
        jobs.mkdir()

        def failed_launch(script, args, src, kind, *, initial_state=None, job_id=None):
            (jobs / f"{job_id}.json").write_text(json.dumps(
                {**(initial_state or {}), "state": "queued", "kind": kind, "file": str(src)}),
                encoding="utf-8")
            raise OSError("synthetic process creation failure")

        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
             mock.patch.object(core, "JOBS", jobs), \
             mock.patch.object(core, "launch", side_effect=failed_launch):
            started = core.start_workflow(self.source)
            saved = workflow.get(self.store, started["request_id"])
            self.assertEqual(started["state"], "interrupted")
            self.assertEqual(saved["state"], "interrupted")
            self.assertEqual([(run["kind"], run["state"]) for run in saved["runs"]],
                             [("asr", "interrupted")])
            self.assertEqual([step["state"] for step in saved["steps"]], ["interrupted"])
            status = core.workflow_status(started["request_id"])
            self.assertEqual(status["request"]["state"], "interrupted")

    def test_worker_commit_is_linked_atomically_and_recoverable_without_job(self):
        request_id = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request_id)
        request = workflow.get(self.store, request_id)
        layout = recordings.document_layout(self.source, "")
        layout["root"].mkdir()
        root_id, paths = recordings.prepare_new_layout(self.store, layout["root"], layout["paths"])
        data = {"file": str(self.source), "duration": "00:00:01", "speakers": ["Спикер 1"],
                "quality": {}, "review": [], "review_done": False,
                "segments": [{"start": 0, "end": 1, "speaker": "Спикер 1",
                              "words": [{"w": "слово", "s": 0, "e": 1}]}]}
        status = mock.Mock()
        status.data = {"workflow_request_id": request_id}
        target = {"root_id": root_id, "paths": paths, "context": request["context"]}
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            result = worker._save_worker_result(data, self.source, status, target, None, None)
        self.assertEqual(workflow.get(self.store, request_id)["recording_id"], result["recording_id"])
        observed = workflow.observe(self.store, request_id, None)
        self.assertEqual(observed["state"], "processed")
        self.assertEqual(observed["recording_id"], result["recording_id"])

    def test_missing_document_blocks_readiness(self):
        request = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request)
        recording = self.make_recording()
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
             mock.patch("documents._file_digest", side_effect=OSError("synthetic read failure")):
            result = core.workflow_status(request)
        self.assertEqual(result["readiness"]["document_sync"], "error")
        self.assertEqual(result["readiness"]["deliverable"], "blocked")

    def test_backup_disables_inflight_work(self):
        request = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request)
        backup = self.root / "backup.sqlite3"
        self.store.backup(backup)
        copy = storage.open_store(backup)
        try:
            row = copy.db.execute("SELECT state, job_id FROM workflow_requests WHERE request_id=?",
                                  (request,)).fetchone()
            self.assertEqual(row["state"], "interrupted")
            self.assertIsNone(row["job_id"])
        finally:
            copy.close()

    def test_explicit_verification_is_revision_bound_and_preserves_author(self):
        request = workflow.create(self.store, self.source, {"require_human_verification": True})
        workflow.claim_start(self.store, request)
        recording = self.make_recording()
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        snapshot = workflow.verification_snapshot(self.store, request)
        verification = workflow.confirm_verification(self.store, snapshot)
        self.assertEqual(verification["human_verification"], "confirmed")
        self.assertEqual(workflow.confirm_verification(self.store, snapshot), verification)
        row = self.store.db.execute("SELECT context_json FROM workflow_verifications").fetchone()
        self.assertEqual(storage._loads(row["context_json"])["actor_kind"], "human")
        identity = self.store.current_identity()
        self.store.rename_user(identity["user_id"], "Другой снимок имени")
        with self.assertRaises(storage.Conflict):
            workflow.confirm_verification(self.store, snapshot)
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            result = core.workflow_status(request)
        self.assertEqual(result["readiness"]["human_verification"], "confirmed")
        current = self.store.get_current(recording)
        binding = recordings.document_binding(self.store, recording)
        # Новая ревизия без изменения содержания (показ карточки) отметку не снимает (РАР-7, этап 7.2).
        current_review = self.store.get_current(recording)
        self.store.append_review_event(
            recording, {"type": "audio_ended"}, str(uuid.uuid4()),
            recordings.operation_context(self.store, "human"),
            expected_versions={"source_revision": current_review["transcript"]["revision"],
                               "review_revision": current_review["review"]["revision"]},
            review={**current_review["review"]["payload"], "undo": {"review_pack": {"heard": {"": [[1, 2]]}}}})
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            shown = core.workflow_status(request)
        self.assertEqual(shown["readiness"]["human_verification"], "confirmed")
        current = self.store.get_current(recording)
        transcript = json.loads(json.dumps(current["transcript"]["payload"]))
        transcript["segments"][0]["words"][0]["w"] = "другое"
        self.store.commit_change_with_document(
            recording, {"source_revision": current["transcript"]["revision"],
                        "review_revision": current["review"]["revision"]},
            str(uuid.uuid4()), recordings.operation_context(self.store, "human"),
            transcript=transcript, review=current["review"]["payload"], root_id=binding["root_id"],
            generated_at="2026-01-01T00:00:01Z")
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            changed = core.workflow_status(request)
        self.assertEqual(changed["readiness"]["human_verification"], "none")

    def test_abandon_blocks_late_worker_commit(self):
        request_id = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request_id)
        request = workflow.get(self.store, request_id)
        layout = recordings.document_layout(self.source, "")
        layout["root"].mkdir()
        root_id, paths = recordings.prepare_new_layout(self.store, layout["root"], layout["paths"])
        snapshot = workflow.abandon_snapshot(self.store, request_id)
        workflow.abandon(self.store, snapshot)
        status = mock.Mock()
        status.data = {"workflow_request_id": request_id}
        target = {"root_id": root_id, "paths": paths, "context": request["context"]}
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            with self.assertRaises(RuntimeError):
                worker._save_worker_result({}, self.source, status, target, None, None)
        self.assertIsNone(workflow.get(self.store, request_id)["recording_id"])

    def test_abandoned_request_stops_worker_before_voice_profile_is_touched(self):
        """T274-1: запоздавший прежний worker после отказа не доходит до пополнения профиля голосов."""
        request_id = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request_id)
        request = workflow.get(self.store, request_id)
        status = mock.Mock()
        status.data = {"workflow_request_id": request_id}
        target = {"root_id": "r", "paths": {}, "context": request["context"]}
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            worker._require_workflow_allows(status, target, self.source)           # живой запрос — проходит
            worker._require_workflow_allows(mock.Mock(data={}), target, self.source)   # без запроса — как раньше
            workflow.abandon(self.store, workflow.abandon_snapshot(self.store, request_id))
            with self.assertRaises(RuntimeError):
                worker._require_workflow_allows(status, target, self.source)

    def test_launch_again_blocks_old_worker_at_both_points_and_records_the_reason(self):
        """T274-1: после «Запустить снова» прежний worker не пополняет профиль и не сохраняет результат."""
        request_id = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request_id)
        workflow.mark_launch_interrupted(self.store, request_id)
        request = workflow.get(self.store, request_id)
        layout = recordings.document_layout(self.source, "")
        layout["root"].mkdir()
        root_id, paths = recordings.prepare_new_layout(self.store, layout["root"], layout["paths"])
        status = mock.Mock()
        status.data = {"workflow_request_id": request_id}
        target = {"root_id": root_id, "paths": paths, "context": request["context"]}
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(core, "start_workflow", return_value={"request_id": "new", "job_id": "j"}) as start:
            done = core.workflow_launch_again(request_id, False)
            self.assertEqual(done["replaced_request_id"], request_id)
            start.assert_called_once()
            with self.assertRaises(RuntimeError):                   # точка 1: пополнение профиля голосов
                worker._require_workflow_allows(status, target, self.source)
            with self.assertRaises(RuntimeError):                   # точка 2: сохранение результата
                worker._save_worker_result({}, self.source, status, target, None, None)
        after = workflow.get(self.store, request_id)
        self.assertEqual((after["state"], after["recording_id"]), ("failed", None))
        reasons = [storage._loads(row["result_json"]).get("reason") for row in self.store.db.execute(
            "SELECT s.result_json FROM workflow_steps s JOIN workflow_runs r USING(run_id) "
            "WHERE r.request_id=? AND r.kind='asr'", (request_id,))]
        self.assertTrue(any(reason and "Запустить снова" in reason for reason in reasons), reasons)

    def interrupted_request_for_worker(self):
        request_id = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request_id)
        workflow.mark_launch_interrupted(self.store, request_id)
        status = mock.Mock()
        status.data = {"workflow_request_id": request_id}
        target = {"root_id": "r", "paths": {}, "context": workflow.get(self.store, request_id)["context"]}
        return request_id, status, target

    def run_auto_learn(self, status, target, during_learn=None, learned=("earlier.transcript.json",),
                       sufficiency=None):
        """Автопополнение профиля группы прежним worker (синтетика): learn подменён, запись профиля — тоже."""
        import paths
        import settings
        import voices
        groups = self.root / "groups"

        def learn(prof, *args, **kwargs):
            if during_learn:
                during_learn()                       # человек действует, пока worker пересчитывает голоса
            return list(learned)

        enough = iter(sufficiency or ())

        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(paths, "GROUPS", groups), \
                mock.patch.object(voices, "learn", side_effect=learn), \
                mock.patch.object(voices, "backup_profile") as backup, \
                mock.patch.object(voices, "save_profile") as save, \
                mock.patch.object(settings, "save_group_voice_settings",
                                  wraps=settings.save_group_voice_settings) as save_settings, \
                mock.patch.object(voices, "profile_sufficiency",
                                  side_effect=lambda *a: {"sufficient": next(enough, False)}):
            try:
                worker.prepare_group_voice_profile(
                    "synthetic-group", self.source, object(), ["Анна"], {},
                    write_guard=lambda: worker._workflow_write_guard(status, target, self.source))
                refused = None
            except worker._WorkflowRefused as ex:
                refused = ex
        self.settings_saves = save_settings.call_count
        self.sufficient_saves = sum(1 for call in save_settings.call_args_list
                                    if call.args[1].get("reason") == "sufficient")
        self.settings_file = groups / "synthetic-group" / "voice-settings.json"
        return refused, backup, save

    def test_launch_again_during_voice_learning_blocks_profile_write(self):
        """T274b-1: прежний worker прошёл раннюю проверку, а «Запустить снова» нажали во время пересчёта голосов —
        резерв и файл профиля не пишутся, worker останавливается."""
        request_id, status, target = self.interrupted_request_for_worker()
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            worker._require_workflow_allows(status, target, self.source)      # ранняя проверка пройдена

        def press_launch_again():
            with mock.patch.object(core, "_workflow_start_preflight", return_value=[]), \
                    mock.patch.object(core, "start_workflow", return_value={"request_id": "new", "job_id": "j"}):
                core.workflow_launch_again(request_id, False)

        refused, backup, save = self.run_auto_learn(status, target, during_learn=press_launch_again)
        self.assertIsInstance(refused, RuntimeError)
        backup.assert_not_called()
        save.assert_not_called()
        self.assertEqual(workflow.get(self.store, request_id)["state"], "failed")

    def test_launch_again_during_learning_blocks_sufficient_group_settings_write(self):
        """T274c-1: пересчёт ничего не записал в профиль, но признал его достаточным, а «Запустить снова» нажали
        во время пересчёта — запись настроек группы (auto_learn: false) не делается."""
        request_id, status, target = self.interrupted_request_for_worker()

        def press_launch_again():
            with mock.patch.object(core, "_workflow_start_preflight", return_value=[]), \
                    mock.patch.object(core, "start_workflow", return_value={"request_id": "new", "job_id": "j"}):
                core.workflow_launch_again(request_id, False)

        refused, _backup, save = self.run_auto_learn(status, target, during_learn=press_launch_again, learned=(),
                                                     sufficiency=(False, True))
        self.assertIsInstance(refused, RuntimeError)
        save.assert_not_called()
        self.assertEqual(self.sufficient_saves, 0)
        settings_text = self.settings_file.read_text(encoding="utf-8")     # первичная запись была до отказа
        self.assertNotIn("sufficient", settings_text)

    def test_cancelled_request_with_already_sufficient_profile_writes_no_group_settings(self):
        """T274c-1: профиль уже достаточен (запись профиля не вызывается), запрос отменён после ранней проверки —
        ни первичной записи настроек группы, ни «достаточно»."""
        request_id, status, target = self.interrupted_request_for_worker()
        workflow.abandon(self.store, workflow.abandon_snapshot(self.store, request_id))
        refused, backup, save = self.run_auto_learn(status, target, sufficiency=(True,))
        self.assertIsInstance(refused, RuntimeError)
        backup.assert_not_called()
        save.assert_not_called()
        self.assertEqual(self.settings_saves, 0)
        self.assertFalse(self.settings_file.exists())

    def test_live_request_with_sufficient_profile_still_records_it(self):
        _request_id, status, target = self.interrupted_request_for_worker()
        refused, _backup, _save = self.run_auto_learn(status, target, sufficiency=(True,))
        self.assertIsNone(refused)
        self.assertEqual(self.sufficient_saves, 1)
        self.assertIn("sufficient", self.settings_file.read_text(encoding="utf-8"))

    def test_live_request_still_lets_worker_write_profile(self):
        _request_id, status, target = self.interrupted_request_for_worker()
        refused, backup, save = self.run_auto_learn(status, target)
        self.assertIsNone(refused)
        backup.assert_called_once()
        save.assert_called_once()

    def test_profile_write_guard_holds_off_abandon_until_write_ends(self):
        """T274b-1: проверка и запись — под одной пишущей транзакцией; отказ не проскакивает между ними."""
        request_id, status, target = self.interrupted_request_for_worker()
        dbpath = self.root / "state.sqlite3"
        other = storage.open_store(dbpath)
        self.addCleanup(other.close)
        other.db.execute("PRAGMA busy_timeout=50")
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            with worker._workflow_write_guard(status, target, self.source):
                snapshot = workflow.abandon_snapshot(other, request_id)
                with self.assertRaises(storage.Busy):
                    workflow.abandon(other, snapshot)
            workflow.abandon(other, workflow.abandon_snapshot(other, request_id))       # после записи — проходит
            with self.assertRaises(worker._WorkflowRefused):
                with worker._workflow_write_guard(status, target, self.source):
                    self.fail("после отказа блок записи не выполняется")

    def test_worker_main_passes_the_guard_to_profile_auto_learning(self):
        import inspect
        source = inspect.getsource(worker.main)
        self.assertIn("write_guard=lambda: _workflow_write_guard(st, sqlite_target, src)", source)
        self.assertIn("except _WorkflowRefused:", source)

    def test_launch_again_does_not_cancel_old_request_when_new_one_is_refused_up_front(self):
        """T274b-2: новый запуск отказал бы до создания запроса (например, имя группы) — прежний не отменяется."""
        request_id, _status, _target = self.interrupted_request_for_worker()
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(core, "_workflow_start_preflight",
                                  side_effect=core.CoreError("Имя группы может содержать только буквы")), \
                mock.patch.object(core, "start_workflow") as start:
            with self.assertRaises(core.CoreError):
                core.workflow_launch_again(request_id, False)
            start.assert_not_called()
        after = workflow.get(self.store, request_id)
        self.assertEqual(after["state"], "interrupted")
        self.assertTrue(after["launch_note"])

    def test_launch_again_records_truthfully_when_new_request_fails_after_cancel(self):
        """T274b-2: сбой создания нового запроса уже после отмены — в истории не «заменён», а «новый не создан»."""
        request_id, _status, _target = self.interrupted_request_for_worker()
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(core, "_workflow_start_preflight", return_value=[]), \
                mock.patch.object(core, "start_workflow", side_effect=storage.StorageError("synthetic failure")):
            with self.assertRaises(core.CoreError) as caught:
                core.workflow_launch_again(request_id, False)
        self.assertIn("новый не создан", str(caught.exception))
        self.assertEqual(workflow.get(self.store, request_id)["state"], "failed")
        reasons = [storage._loads(row["result_json"]).get("reason") for row in self.store.db.execute(
            "SELECT s.result_json FROM workflow_steps s JOIN workflow_runs r USING(run_id) "
            "WHERE r.request_id=? AND r.kind='asr'", (request_id,))]
        self.assertTrue(reasons and all("создать не удалось" in reason for reason in reasons), reasons)
        self.assertFalse(any("заменён новым" in reason for reason in reasons), reasons)

    def test_launch_again_tells_the_truth_when_new_request_is_saved_but_not_started(self):
        """T274c-2: workflow.create прошёл, claim_start упал — новый запрос есть, и это сказано с его номером;
        он помечен «запуск не подтвердился» (можно запустить снова или отменить), worker не запускался."""
        request_id, _status, _target = self.interrupted_request_for_worker()
        dbpath = self.root / "state.sqlite3"
        before = {row["request_id"] for row in self.store.db.execute("SELECT request_id FROM workflow_requests")}
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(workflow, "claim_start", side_effect=storage.StorageError("synthetic failure")), \
                mock.patch.object(core, "start_transcription") as launch:
            with self.assertRaises(core.CoreError) as caught:
                core.workflow_launch_again(request_id, False)
            launch.assert_not_called()
        created = {row["request_id"] for row in self.store.db.execute(
            "SELECT request_id FROM workflow_requests")} - before
        self.assertEqual(len(created), 1)
        new_id = created.pop()
        self.assertIn(new_id, str(caught.exception))
        self.assertIn("сохранён", str(caught.exception))
        self.assertNotIn("не создан", str(caught.exception))
        new = workflow.get(self.store, new_id)
        self.assertEqual(new["state"], "interrupted")
        self.assertTrue(new["launch_note"])
        # T274d-3: уровни согласованы — ASR-run и его шаг тоже interrupted, не queued
        self.assertEqual([run["state"] for run in new["runs"] if run["kind"] == "asr"], ["interrupted"])
        self.assertEqual([row["state"] for row in self.store.db.execute(
            "SELECT s.state FROM workflow_steps s JOIN workflow_runs r USING(run_id) "
            "WHERE r.request_id=? AND r.kind='asr'", (new_id,))], ["interrupted"])
        reasons = [storage._loads(row["result_json"]).get("reason") for row in self.store.db.execute(
            "SELECT s.result_json FROM workflow_steps s JOIN workflow_runs r USING(run_id) "
            "WHERE r.request_id=? AND r.kind='asr'", (request_id,))]
        self.assertTrue(reasons and all(new_id in reason and "не запускалась" in reason for reason in reasons),
                        reasons)

    def test_failed_start_does_not_overwrite_a_cancel_made_meanwhile(self):
        """T274d-1, T274d-2: claim_start прошёл, человек успел отменить запрос, затем чтение упало — отмена
        остаётся (failed, без «Запустить снова»), а сообщение называет настоящее состояние."""
        orig_get = workflow.get
        done = []

        def get_after_cancel(store, request_id):
            if not done:
                done.append(True)
                with mock.patch.object(workflow, "get", orig_get):
                    workflow.abandon(store, workflow.abandon_snapshot(store, request_id))
                raise storage.StorageError("synthetic read failure")
            return orig_get(store, request_id)

        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(workflow, "get", side_effect=get_after_cancel), \
                mock.patch.object(core, "start_transcription") as launch:
            with self.assertRaises(core.WorkflowNotStarted) as caught:
                core.start_workflow(self.source, {})
            launch.assert_not_called()
        request = workflow.get(self.store, caught.exception.request_id)
        self.assertEqual(request["state"], "failed")
        self.assertIsNone(request["launch_note"])
        self.assertFalse(caught.exception.marked)
        self.assertIn("«failed»", str(caught.exception))
        self.assertNotIn("запуск не подтвердился", str(caught.exception))
        self.assertFalse(workflow.mark_launch_interrupted(self.store, request["request_id"]))
        self.assertEqual(workflow.get(self.store, request["request_id"])["state"], "failed")

    def test_failed_launch_after_cancel_answers_with_the_real_state(self):
        """T274e-1: запуск worker сорвался, а человек к этому времени отменил запрос — ответ «failed», не
        «interrupted»: экран не покажет «запуск не подтвердился» и кнопки повтора у отменённого."""
        def cancel_then_fail(*args, **kwargs):
            request_id = kwargs["workflow_request_id"]
            workflow.abandon(self.store, workflow.abandon_snapshot(self.store, request_id))
            raise OSError("synthetic launch failure")

        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(core, "start_transcription", side_effect=cancel_then_fail):
            result = core.start_workflow(self.source, {})
        self.assertEqual(result["state"], "failed")
        self.assertIn("«failed»", result["note"])
        request = workflow.get(self.store, result["request_id"])
        self.assertEqual(request["state"], "failed")
        self.assertIsNone(request["launch_note"])

    def start_with_launch(self, launch):
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(core, "_cloud_require", return_value=([], False)), \
                mock.patch.object(core, "start_transcription", side_effect=launch):
            return core.start_workflow(self.source, {})

    def test_start_answers_with_state_from_the_database(self):
        """T274f-1: каждый ответ запуска несёт состояние запроса из базы — по нему экран пишет текст."""
        self.assertEqual(self.start_with_launch(lambda *a, **k: None)["state"], "starting")
        failed = self.start_with_launch(mock.Mock(side_effect=OSError("synthetic launch failure")))
        self.assertEqual(failed["state"], "interrupted")

    def test_failed_launch_of_already_running_request_reports_running(self):
        """T274f-2: запуск «упал», а worker уже успел перевести запрос в running — ответ running, не «не запущен»."""
        def running_then_fail(*args, **kwargs):
            with self.store._transaction():
                self.store.db.execute("UPDATE workflow_requests SET state='running' WHERE request_id=?",
                                      (kwargs["workflow_request_id"],))
            raise OSError("synthetic launch failure")

        result = self.start_with_launch(running_then_fail)
        self.assertEqual(result["state"], "running")
        self.assertEqual(workflow.get(self.store, result["request_id"])["state"], "running")

    def test_cloud_folder_change_after_create_closes_request_without_relaunch(self):
        """T274f-3: папка документов сменилась после создания запроса — вопрос человеку несёт номер и состояние
        закрытого запроса, а сам запрос отменён (без «Запустить снова»): ответ на вопрос не даст второго запроса."""
        def folder_changed(*args, **kwargs):
            raise core.CloudQuestion({"text": "Запись в облачной папке.", "client": "Synthetic", "scopes": ["folder"],
                                      "folder": "f", "folder_path": "C:/synthetic"})

        with self.assertRaises(core.CloudQuestion) as caught:
            self.start_with_launch(folder_changed)
        question = caught.exception.question
        self.assertEqual(question["closed_state"], "failed")
        request = workflow.get(self.store, question["closed_request_id"])
        self.assertEqual(request["state"], "failed")
        self.assertIsNone(request["launch_note"])

    def test_launch_again_failed_history_fix_does_not_hide_the_message(self):
        """T274c-2: и запись исправленной причины не удалась — человек всё равно видит понятный отказ."""
        request_id, _status, _target = self.interrupted_request_for_worker()
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(core, "_workflow_start_preflight", return_value=[]), \
                mock.patch.object(core, "start_workflow", side_effect=storage.StorageError("synthetic failure")), \
                mock.patch.object(core, "_workflow_note_replacement_failed",
                                  side_effect=storage.StorageError("history failure")):
            with self.assertRaises(core.CoreError) as caught:
                core.workflow_launch_again(request_id, False)
        self.assertIn("новый не создан", str(caught.exception))
        self.assertIn("Историю прежнего запроса исправить не удалось", str(caught.exception))

    def test_busy_database_gives_a_clear_refusal_and_changes_nothing(self):
        """T274c-3: отмена упёрлась в занятую базу (дольше срока ожидания) — понятный отказ, запрос прежний."""
        request_id, _status, _target = self.interrupted_request_for_worker()
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
                mock.patch.object(core, "_workflow_start_preflight", return_value=[]), \
                mock.patch.object(workflow, "abandon", side_effect=storage.Busy("database is busy")), \
                mock.patch.object(core, "start_workflow") as start:
            for call in (lambda: core.workflow_launch_again(request_id, False),
                         lambda: core.workflow_abandon(workflow.abandon_snapshot(self.store, request_id))):
                with self.assertRaises(core.CoreError) as caught:
                    call()
                self.assertIn("База занята", str(caught.exception))
            start.assert_not_called()
        self.assertEqual(workflow.get(self.store, request_id)["state"], "interrupted")

    def test_launch_again_preflight_uses_the_same_checks_as_start(self):
        with self.assertRaises(core.CoreError):
            core._workflow_start_preflight(self.source, {"speaker_hints": {"group": "плохое имя",
                                                                           "enroll_profile": True}})
        self.assertEqual(core._workflow_start_preflight(self.source, {}), [])

    def test_abandon_cannot_discard_already_committed_recording(self):
        request = workflow.create(self.store, self.source)
        workflow.claim_start(self.store, request)
        snapshot = workflow.abandon_snapshot(self.store, request)
        recording = self.make_recording()
        self.attach_recording(request, recording)
        with self.assertRaises(storage.Conflict):
            workflow.abandon(self.store, snapshot)

    def test_long_recording_parts_survive_reopen_and_assemble_once(self):
        request = workflow.create(self.store, self.source, {"require_conspect": True})
        workflow.claim_start(self.store, request)
        recording = self.make_recording(count=501)
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        first = workflow.model_part(self.store, request, 0)
        second = workflow.model_part(self.store, request, 1)
        self.assertEqual((len(first["task"]["words"]), len(second["task"]["words"])), (500, 1))
        def response(part):
            return {"source_revision": part["task"]["source_revision"], "sections": [{
                "text": "Итог блока.", "evidence": [word["word_id"] for word in part["task"]["words"]]}]}
        self.assertEqual(workflow.accept_model_part(self.store, request, 0, response(first))["state"], "waiting_model")
        different = response(first)
        different["sections"][0]["text"] = "Другой итог."
        with self.assertRaises(storage.Conflict):
            workflow.accept_model_part(self.store, request, 0, different)
        self.store.close()
        self.store = storage.open_store(self.root / "state.sqlite3")
        self.assertEqual(workflow.accept_model_part(self.store, request, 1, response(second))["state"], "completed")
        self.assertEqual(workflow.accept_model_part(self.store, request, 1, response(second))["state"], "completed")
        self.assertEqual(len(self.store.list_conspects(recording)), 1)

    # ---------- РАР-1: реплики, условные метки говорящих, границы блоков ----------

    @staticmethod
    def segment(speaker, texts, start=0.0):
        """Синтетическая реплика: слова по секунде, начиная с start."""
        return {"start": start, "end": start + len(texts), "speaker": speaker,
                "words": [{"w": text, "s": start + i, "e": start + i + 0.5} for i, text in enumerate(texts)]}

    def ready_request(self, **recording):
        request = workflow.create(self.store, self.source, {"require_conspect": True})
        workflow.claim_start(self.store, request)
        recording_id = self.make_recording(**recording)
        self.attach_recording(request, recording_id)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording_id})
        return request, recording_id

    def all_parts(self, request):
        first = workflow.model_part(self.store, request, 0)
        return [first] + [workflow.model_part(self.store, request, index)
                          for index in range(1, first["part_count"])]

    @staticmethod
    def part_answer(part, text="Итог блока."):
        return {"source_revision": part["task"]["source_revision"], "sections": [{
            "text": text, "evidence": [word["word_id"] for word in part["task"]["words"]]}]}

    def conspect_files(self, recording_id):
        saved = self.store.list_conspects(recording_id)[0]
        root = recordings.document_binding(self.store, recording_id)["root"]
        return saved["payload"], (root / saved["md_relative"]).read_text(encoding="utf-8")

    def test_new_task_is_version_3_with_labels_instead_of_names(self):
        request, _ = self.ready_request(segments=[
            self.segment("Анна Синтетическая", ["добрый", "день."]),
            self.segment("Спикер 2", ["да"], start=2),
            self.segment(None, ["шум"], start=3),
            self.segment("Анна Синтетическая", ["начнём"], start=4)])
        task = workflow.prepare_model_task(self.store, request)
        self.assertEqual((task["version"], task["unlocated_doubts"]), (3, 0))
        self.assertEqual(task["turns"], [
            {"turn": 1, "speaker": "Участник 1"}, {"turn": 2, "speaker": "Участник 2"},
            {"turn": 3, "speaker": "Говорящий не определён"}, {"turn": 4, "speaker": "Участник 1"}])
        self.assertEqual([(word["text"], word["turn"]) for word in task["words"]],
                         [("добрый", 1), ("день.", 1), ("да", 2), ("шум", 3), ("начнём", 4)])
        self.assertEqual(set(task["words"][0]), {"word_id", "text", "uncertain", "turn"})
        dumped = json.dumps(task, ensure_ascii=False)
        for private in ("Анна", "Синтетическая", "Спикер", str(self.source), "synthetic.wav"):
            self.assertNotIn(private, dumped)
        self.assertEqual(workflow.get(self.store, request)["model_task"], task)

    def test_block_ends_on_turn_boundary(self):
        request, _ = self.ready_request(segments=[
            self.segment("Спикер 1", ["слово"] * 300),
            self.segment("Спикер 2", ["слово"] * 300, start=300),
            self.segment("Спикер 1", ["слово"] * 100, start=600)])
        task = workflow.prepare_model_task(self.store, request)
        parts = self.all_parts(request)
        self.assertEqual([len(part["task"]["words"]) for part in parts], [300, 400])
        self.assertEqual([[turn["turn"] for turn in part["task"]["turns"]] for part in parts], [[1], [2, 3]])
        self.assertEqual([word for part in parts for word in part["task"]["words"]], task["words"])
        self.assertTrue(all(len(part["task"]["words"]) <= workflow.MODEL_PART_WORDS for part in parts))
        self.assertEqual(workflow.accept_model_part(self.store, request, 0, self.part_answer(parts[0]))["state"],
                         "waiting_model")
        self.assertEqual(workflow.accept_model_part(self.store, request, 1, self.part_answer(parts[1]))["state"],
                         "completed")

    def test_long_turn_is_split_at_sentence_end_without_losing_or_repeating_words(self):
        texts = [f"с{i}" for i in range(1200)]
        texts[449] = "конец."          # 450-е слово кончает предложение
        texts[899] = "да?»"            # 900-е — тоже, с закрывающей кавычкой
        request, _ = self.ready_request(segments=[
            self.segment("Спикер 1", ["привет"] * 10),
            self.segment("Спикер 2", texts, start=10),
            self.segment("Спикер 1", ["пока"] * 5, start=1210)])
        task = workflow.prepare_model_task(self.store, request)
        parts = self.all_parts(request)
        # короткая реплика; длинная реплика тремя кусками; её хвост вместе со следующей репликой
        self.assertEqual([len(part["task"]["words"]) for part in parts], [10, 450, 450, 305])
        self.assertEqual(parts[1]["task"]["words"][-1]["text"], "конец.")
        self.assertEqual(parts[2]["task"]["words"][-1]["text"], "да?»")
        self.assertEqual([[turn["turn"] for turn in part["task"]["turns"]] for part in parts],
                         [[1], [2], [2], [2, 3]])
        ids = [word["word_id"] for part in parts for word in part["task"]["words"]]
        self.assertEqual(ids, [word["word_id"] for word in task["words"]])
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 1215)

    def test_long_turn_without_sentence_end_is_split_at_the_limit(self):
        request, _ = self.ready_request(segments=[self.segment("Спикер 1", ["слово"] * 1200)])
        task = workflow.prepare_model_task(self.store, request)
        parts = self.all_parts(request)
        self.assertEqual([len(part["task"]["words"]) for part in parts], [500, 500, 200])
        self.assertEqual([word for part in parts for word in part["task"]["words"]], task["words"])

    def test_part_bounds_cover_every_word_exactly_once(self):
        cases = {
            "пусто": [],
            "ровно предел": [500],
            "мелкие реплики": [7] * 200,
            "длинная среди коротких": [3, 1700, 499, 2, 501],
        }
        for name, sizes in cases.items():
            with self.subTest(name=name):
                words, turns = [], []
                for number, size in enumerate(sizes, 1):
                    turns.append({"turn": number, "speaker": "Участник 1"})
                    words += [{"word_id": f"{number}-{i}", "text": "конец." if i % 97 == 96 else "слово",
                               "turn": number} for i in range(size)]
                task = workflow.model_tasks.build("recording", 1, words, turns=turns)
                bounds = workflow._part_bounds(task)
                self.assertEqual([start for start, _ in bounds], [0] + [end for _, end in bounds][:-1] if bounds else [])
                self.assertEqual(bounds[-1][1] if bounds else 0, len(words))
                self.assertTrue(all(0 < end - start <= workflow.MODEL_PART_WORDS for start, end in bounds))
                for start, end in bounds:      # блок кончается на границе реплики или посреди длинной
                    if end < len(words) and words[end]["turn"] == words[end - 1]["turn"]:
                        self.assertGreater(sizes[words[end]["turn"] - 1], workflow.MODEL_PART_WORDS)
                    workflow._part_task(task, (start, end))

    def test_saved_version_1_task_is_finished_and_replayed_unchanged(self):
        # 300 + 201 слово: версия 2 разрезала бы по границе реплики (300 и 201), версия 1 — 500 и 1.
        request, recording = self.ready_request(segments=[
            self.segment("Анна", ["слово"] * 300), self.segment("Спикер 2", ["слово"] * 201, start=300)])
        fresh = workflow.prepare_model_task(self.store, request)
        legacy = workflow.model_tasks.build(
            fresh["recording_id"], fresh["source_revision"],
            [{key: value for key, value in word.items() if key != "turn"} for word in fresh["words"]],
            fresh["goal"], fresh["review_revision"])
        self.assertNotIn("version", legacy)
        with self.store._transaction():        # так задание лежало в базе до версии 2
            self.store.db.execute("UPDATE workflow_requests SET model_task_json=? WHERE request_id=?",
                                  (storage._json(legacy), request))
        self.assertEqual(workflow.prepare_model_task(self.store, request), legacy)
        parts = self.all_parts(request)
        self.assertEqual([len(part["task"]["words"]) for part in parts], [500, 1])
        self.assertTrue(all("version" not in part["task"] and "turns" not in part["task"]
                            and "turn" not in part["task"]["words"][0] for part in parts))
        self.assertEqual(workflow.get(self.store, request)["model_task"], legacy)
        self.assertEqual(workflow.accept_model_part(self.store, request, 0, self.part_answer(parts[0]))["state"],
                         "waiting_model")
        self.store.close()
        self.store = storage.open_store(self.root / "state.sqlite3")
        done = workflow.accept_model_part(self.store, request, 1, self.part_answer(parts[1]))
        self.assertEqual(done["state"], "completed")
        # повтор блока и целого ответа после завершения
        self.assertEqual(workflow.accept_model_part(self.store, request, 1, self.part_answer(parts[1]))["state"],
                         "completed")
        whole = {"source_revision": legacy["source_revision"],
                 "sections": [self.part_answer(part)["sections"][0] for part in parts]}
        self.assertEqual(workflow.accept_model_result(self.store, request, whole), done["result"])
        self.assertEqual(workflow.get(self.store, request)["model_task"], legacy)
        payload, md = self.conspect_files(recording)
        # файл версии 1 — прежнего вида: без расшифровки меток и времени
        import conspect
        self.assertTrue(md.startswith("# Конспект\n\nСоздан моделью; проверка человеком не подтверждена.\n\n"
                                      + conspect.INFO_MARK + "\nСобытие: "))
        self.assertIn("Составлен: моделью OpenAI через OpenCode\n", md)
        self.assertTrue(md.endswith("\n\nИтог блока.\n\nИтог блока.\n"))
        self.assertNotIn("Участники", md)
        self.assertNotIn("speaker_labels", payload)
        self.assertEqual(len(self.store.list_conspects(recording)), 1)
        self.assertEqual(md.count("Создан моделью"), 1)       # строку ставит render, не дописывает workflow (О260-1)
        # пересборка (её запускает любой apply_answers / refresh_conspects) не теряет заголовок и оговорку (О260-1)
        import paths
        binding = recordings.document_binding(self.store, recording)
        with mock.patch.object(paths, "STATE_DB", self.root / "state.sqlite3"):
            conspect.rerender(binding["root"] / binding["paths"]["json"])
        self.assertEqual(self.store.list_conspects(recording)[0]["current_revision"], 2)    # файл правда пересобран
        _, rebuilt = self.conspect_files(recording)
        self.assertTrue(rebuilt.startswith("# Конспект\n\nСоздан моделью; проверка человеком не подтверждена.\n\n"
                                           + conspect.INFO_MARK + "\n"), rebuilt)
        self.assertEqual(rebuilt.count("Создан моделью"), 1)
        self.assertIn("Составлен: моделью OpenAI через OpenCode\n", rebuilt)
        self.assertTrue(rebuilt.rstrip("\n").endswith("\n\nИтог блока.\n\nИтог блока."))
        # новое поколение задания для того же запроса (явное «начать заново») — уже текущей версии 3
        self.assertEqual(workflow.prepare_model_task(self.store, request), legacy)
        self.assertEqual(workflow.prepare_model_task(self.store, request, restart=True)["version"], 3)

    def test_conspect_file_explains_labels_and_gives_section_time(self):
        request, recording = self.ready_request(
            speaker_names={"Спикер 3": "Борис Синтетический"},
            segments=[self.segment("Анна Синтетическая", ["обсудим", "план."], start=75),
                      self.segment("Спикер 2", ["согласен"], start=3725),
                      self.segment("Спикер 3", ["хорошо"], start=3730),
                      self.segment(None, ["шум"], start=3735)])
        task = workflow.prepare_model_task(self.store, request)
        ids = [word["word_id"] for word in task["words"]]
        answer = {"source_revision": task["source_revision"], "sections": [
            {"text": "Участник 1 предложил обсудить план.", "evidence": ids[:2]},
            {"text": "Участник 2 и Участник 3 согласились.", "evidence": ids[2:]}]}
        workflow.accept_model_result(self.store, request, answer)
        payload, md = self.conspect_files(recording)
        self.assertTrue(md.startswith("# Конспект\n\nСоздан моделью; проверка человеком не подтверждена.\n\n"))
        self.assertIn("- Участник 1 — Анна Синтетическая\n", md)
        self.assertIn("- Участник 2 — имя не указано (в стенограмме: Спикер 2)\n", md)
        self.assertIn("- Участник 3 — Борис Синтетический\n", md)
        self.assertIn("- Говорящий не определён — ", md)
        self.assertIn("[00:01:15]\nУчастник 1 предложил обсудить план.", md)
        self.assertIn("[01:02:05]\nУчастник 2 и Участник 3 согласились.", md)
        self.assertLess(md.index("Участник 1 — Анна"), md.index("[00:01:15]"))
        # метка привязана к словам (первое слово каждой её реплики), имён в привязке нет
        self.assertEqual(payload["speaker_labels"], [
            {"label": "Участник 1", "word_ids": [ids[0]]}, {"label": "Участник 2", "word_ids": [ids[2]]},
            {"label": "Участник 3", "word_ids": [ids[3]]},
            {"label": "Говорящий не определён", "word_ids": [ids[4]]}])
        self.assertEqual(payload["evidence"], answer["sections"])       # ответ модели сохранён как есть
        self.assertIn("[00:01:15]", payload["template"])                # время переживает пересборку
        self.assertNotIn("Анна", payload["template"])
        # имена и время остаются на этом компьютере: в сохранённом задании их нет
        stored_task = workflow.get(self.store, request)["model_task"]
        stored = json.dumps(stored_task, ensure_ascii=False)
        for private in ("Анна", "Борис", "Синтетическ", "Спикер"):
            self.assertNotIn(private, stored)
        self.assertTrue(all(set(word) == {"word_id", "text", "uncertain", "turn"} for word in stored_task["words"]))
        self.assertTrue(all(set(turn) == {"turn", "speaker"} for turn in stored_task["turns"]))
        self.assertEqual(workflow.accept_model_result(self.store, request, answer)["sections"], answer["sections"])
        self.assertEqual(self.conspect_files(recording)[1], md)

    def test_label_legend_survives_rebuild_and_shows_current_names_after_rename(self):
        import paths
        import transcript
        # основной сценарий: свёртка создана сразу после распознавания, говорящие ещё безымянные
        request, recording = self.ready_request(segments=[
            self.segment("Спикер 1", ["обсудим", "план."], start=75),
            self.segment("Спикер 2", ["согласен"], start=80),
            self.segment("Спикер 1", ["тогда", "начнём"], start=85)])
        task = workflow.prepare_model_task(self.store, request)
        ids = [word["word_id"] for word in task["words"]]
        workflow.accept_model_result(self.store, request, {"source_revision": task["source_revision"], "sections": [
            {"text": "Участник 1 предложил план, Участник 2 согласился.", "evidence": ids}]})
        payload, md = self.conspect_files(recording)
        self.assertIn("- Участник 1 — имя не указано (в стенограмме: Спикер 1)\n", md)
        self.assertEqual(payload["speaker_labels"][0], {"label": "Участник 1", "word_ids": [ids[0], ids[3]]})
        binding = recordings.document_binding(self.store, recording)
        json_path = binding["root"] / binding["paths"]["json"]
        md_path = binding["root"] / binding["paths"]["md"]
        with mock.patch.object(paths, "STATE_DB", self.root / "state.sqlite3"):
            renamed, unknown = transcript.rename(json_path, md_path, {"Спикер 1": "Вера Синтетическая"})
        self.assertEqual(unknown, [])
        self.assertNotIn("error", renamed["_conspects"])
        saved = self.store.list_conspects(recording)[0]
        self.assertEqual(saved["current_revision"], 2)          # файл пересобран после переименования
        payload, md = self.conspect_files(recording)
        self.assertTrue(md.startswith("# Конспект\n\nСоздан моделью; проверка человеком не подтверждена.\n\n"))
        self.assertIn("- Участник 1 — Вера Синтетическая\n", md)
        self.assertIn("- Участник 2 — имя не указано (в стенограмме: Спикер 2)\n", md)
        self.assertNotIn("Спикер 1", md)
        self.assertIn("[00:01:15]\nУчастник 1 предложил план, Участник 2 согласился.", md)
        self.assertEqual(payload["speaker_labels"][0], {"label": "Участник 1", "word_ids": [ids[0], ids[3]]})
        self.assertNotIn("Вера", json.dumps(payload["speaker_labels"], ensure_ascii=False))

    def test_label_legend_follows_words_not_names(self):
        import conspect
        words = lambda *idents: [{"word_id": ident, "w": "слово", "s": 1.0} for ident in idents]
        data = {"recording_id": "r", "source_revision": 2, "speaker_names": {"Спикер 2": "Борис Синтетический"},
                "segments": [{"speaker": "Анна Синтетическая", "words": words("a1", "a2")},
                             {"speaker": "Спикер 2", "words": words("b1")},
                             {"speaker": "Анна Синтетическая", "words": words("a3")},
                             {"speaker": "Спикер 7", "words": words("c1")},
                             {"speaker": None, "words": words("d1")}]}
        obj = {"template": "[00:00:01]\nТекст раздела.", "quotes": {}, "recording_id": "r", "analysis_revision": None,
               "provenance": "model", "speaker_labels": [
                   {"label": "Участник 1", "word_ids": ["a1", "b1", "a3"]},     # часть реплик переотнесена
                   {"label": "Участник 2", "word_ids": ["c1"]},
                   {"label": "Участник 3", "word_ids": ["удалено"]},
                   {"label": "Говорящий не определён", "word_ids": ["d1"]}]}
        md, _ = conspect.render(obj, data, update_last=False)
        self.assertEqual(md, (
            "# Конспект\n\nСоздан моделью; проверка человеком не подтверждена.\n\n"
            "<!-- rus-transcriber: сведения шапки, ставит программа -->\n"
            "Событие: не указано\nДата записи: не установлена\nСоставлен: моделью OpenAI через OpenCode\n"
            "Стенограмма: версия 2\nМеста разбора: неизвестно (данные разбора не переданы)\n\n"
            "Участники (условные метки; имена — по текущей стенограмме):\n\n"
            "- Участник 1 — Анна Синтетическая; часть реплик в текущей стенограмме: Борис Синтетический\n"
            "- Участник 2 — имя не указано (в стенограмме: Спикер 7)\n"
            "- Участник 3 — реплики не найдены в текущей стенограмме\n"
            "- Говорящий не определён — говорящий в стенограмме не указан\n\n"
            "Время в квадратных скобках — начало раздела в записи (часы:минуты:секунды).\n\n"
            "[00:00:01]\nТекст раздела."))
        # после подтверждения человеком на текущей ревизии строка об отсутствии проверки не пишется
        confirmed, _ = conspect.render({**obj, "analysis_revision": 2}, data, update_last=False)
        self.assertTrue(confirmed.startswith("# Конспект\n\nСоздан моделью.\n\n"))
        # конспект без привязки меток: без списка участников и времени, но со сведениями шапки (7.6а)
        plain = {key: value for key, value in obj.items() if key != "speaker_labels"}
        plain_md = conspect.render(plain, data, update_last=False)[0]
        self.assertTrue(plain_md.endswith("\n\n[00:00:01]\nТекст раздела."))
        self.assertNotIn("Участники", plain_md)
        self.assertIn("Составлен: моделью OpenAI через OpenCode\n", plain_md)

    def test_section_time_spans_is_pure_and_tolerates_missing_words(self):
        transcript = {"segments": [
            {"segment_id": "s1", "speaker": "Спикер 1", "words": [
                {"word_id": "a", "w": "раз", "s": 10.0, "e": 10.4}, {"word_id": "b", "w": "два", "s": 11.0, "e": 11.5}]},
            {"segment_id": "s2", "speaker": "Спикер 2", "words": [
                {"word_id": "c", "w": "три", "s": 20.0, "e": 20.2}, {"word_id": "d", "w": "без", "s": 30.0},
                {"word_id": "e", "w": "времени"}]}]}
        sections = [{"text": "Первый.", "evidence": ["b", "a"]}, {"text": "Второй.", "evidence": ["c", "d", "нет"]},
                    {"text": "Третий.", "evidence": ["e", "нет"]}]
        before = json.dumps([transcript, sections], ensure_ascii=False, sort_keys=True)
        spans = workflow.section_time_spans(sections, transcript)
        self.assertEqual(spans, [{"t1": 10.0, "t2": 11.5}, {"t1": 20.0, "t2": 30.0}, {"t1": None, "t2": None}])
        self.assertEqual(json.dumps([transcript, sections], ensure_ascii=False, sort_keys=True), before)
        self.assertEqual(workflow.section_time_spans([], transcript), [])

    def test_section_time_spans_matches_saved_conspect(self):
        request, recording = self.ready_request(segments=[
            self.segment("Спикер 1", ["раз", "два"], start=5), self.segment("Спикер 2", ["три"], start=40)])
        task = workflow.prepare_model_task(self.store, request)
        ids = [word["word_id"] for word in task["words"]]
        workflow.accept_model_result(self.store, request, {"source_revision": task["source_revision"], "sections": [
            {"text": "Начало.", "evidence": ids[:2]}, {"text": "Конец.", "evidence": ids[2:]}]})
        saved = self.store.list_conspects(recording)[0]["payload"]
        snapshot = self.store.get_current(recording)["transcript"]["payload"]
        self.assertEqual(workflow.section_time_spans(saved["evidence"], snapshot),
                         [{"t1": 5, "t2": 6.5}, {"t1": 40, "t2": 40.5}])

    def test_model_task_pages_carry_only_their_turns(self):
        request, _ = self.ready_request(segments=[
            self.segment("Спикер 1", ["раз", "два"]), self.segment("Спикер 2", ["три"], start=2)])
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            first = core.workflow_model_task(request, 0, 2)
            second = core.workflow_model_task(request, 2, 2)
        self.assertEqual((first["version"], first["total_words"], first["next_offset"]), (3, 3, 2))
        self.assertEqual(first["turns"], [{"turn": 1, "speaker": "Участник 1"}])
        self.assertEqual(second["turns"], [{"turn": 2, "speaker": "Участник 2"}])
        self.assertIsNone(second["next_offset"])

    def test_cli_result_file_is_read(self):
        import rt
        result_file = self.root / "response.json"
        result_file.write_text(json.dumps({"example": True}), encoding="utf-8")
        arguments = rt.build().parse_args(["workflow-result", "request", str(result_file)])
        with mock.patch("core.workflow_model_result", return_value={"ok": True}) as action, \
             mock.patch("rt.out"):
            rt.run(arguments)
        action.assert_called_once_with("request", {"example": True})

    def test_confirmation_off_cannot_mark_human_verified(self):
        import server
        action = mock.Mock(return_value={"ok": True})
        with mock.patch.object(server.confirm, "require", return_value="off"):
            result = asyncio.run(server._gated("test", {}, lambda: ["test"], action, require_human=True))
        action.assert_not_called()
        self.assertIn("не выполнено", result)
        with mock.patch.object(server.confirm, "require", return_value="dialog"):
            asyncio.run(server._gated("test", {}, lambda: ["test"], action, require_human=True))
        action.assert_called_once()

    def test_questions_are_bounded_and_do_not_decide_for_human(self):
        request = workflow.create(self.store, self.source, {"question_budget": 1})
        workflow.claim_start(self.store, request)
        recording = self.make_recording(review=[{"id": "r1", "status": "open", "text": "первое"},
                                                 {"id": "r2", "status": "open", "text": "второе"}])
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            one = core.workflow_questions(request)
            again = core.workflow_questions(request)
        self.assertEqual([q["id"] for q in one["questions"]], ["r1"])
        self.assertEqual(one, again)
        self.assertEqual(one["remaining"], 1)
        self.assertNotIn("answer", one["questions"][0])
        current = self.store.get_current(recording)
        review = current["review"]["payload"]
        review["review"][0]["status"] = "resolved"
        binding = recordings.document_binding(self.store, recording)
        self.store.commit_change_with_document(
            recording, {"source_revision": current["transcript"]["revision"],
                        "review_revision": current["review"]["revision"]},
            str(uuid.uuid4()), recordings.operation_context(self.store, "human"),
            review=review, root_id=binding["root_id"], generated_at="2026-01-01T00:00:01Z")
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            after = core.workflow_questions(request)
        self.assertEqual(after["questions"], [])
        self.assertEqual(after["remaining"], 1)

    def test_question_priority_fills_only_unused_slots_after_a_question_closes(self):
        import paths
        import review_pack

        request = workflow.create(self.store, self.source, {"question_budget": 3})
        workflow.claim_start(self.store, request)
        dictionary = self.root / "vocab.json"
        dictionary.write_text(json.dumps({"group": "demo", "terms": ["Лисицын"]}), encoding="utf-8")
        recording = self.make_recording(vocab_path=dictionary, review=[
            {"id": "r1", "status": "open", "text": "первое"},
            {"id": "r2", "status": "open", "text": "слово", "t": 0, "t1": 0, "t2": 1,
             "seg": 0, "w1": 0, "w2": 1},
            {"id": "r3", "status": "resolved", "text": "лисицын", "reasons": ["overlap"]},
            {"id": "r4", "status": "resolved", "text": "", "reasons": ["missed"], "t1": 10, "t2": 13},
        ])
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            before = core.workflow_questions(request)
        self.assertEqual([q["id"] for q in before["questions"]], ["r1", "r2"])
        binding = recordings.document_binding(self.store, recording)
        jp = binding["root"] / binding["paths"]["json"]
        with mock.patch.object(paths, "STATE_DB", dbpath), \
                mock.patch.object(review_pack, "cut_clip", return_value=0):
            pack = review_pack.build(jp, [{"id": "r2", "options": [{"label": "Оставить как есть", "decision": {}}]}])
            review_pack.add_answers(jp, db_record.answers_for(jp, [{"id": "r2", "version": pack["version"], "text": "услышал слово"}]),
                                    "local", trusted_actor="human")
            saved = review_pack.answers_state(jp)["answers"]["r2"]
            self.assertEqual(saved["text"], "услышал слово")

        current = self.store.get_current(recording)
        review = current["review"]["payload"]
        for item, status in zip(review["review"], ("resolved", "open", "open", "open"), strict=True):
            item["status"] = status
        self.store.commit_change_with_document(
            recording, {"source_revision": current["transcript"]["revision"],
                        "review_revision": current["review"]["revision"]},
            str(uuid.uuid4()), recordings.operation_context(self.store, "human"),
            review=review, root_id=binding["root_id"], generated_at="2026-01-01T00:00:01Z")
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            after = core.workflow_questions(request)
            self.assertEqual(core.workflow_questions(request), after)
        self.assertEqual([q["id"] for q in after["questions"]], ["r2", "r3"])
        self.assertEqual(after["questions"][0], before["questions"][1])
        self.assertEqual(after["remaining"], 1)
        with mock.patch.object(paths, "STATE_DB", dbpath):
            self.assertEqual(review_pack.answers_state(jp)["answers"]["r2"], saved)
        slots = self.store.db.execute(
            "SELECT slot, question_id FROM workflow_question_slots WHERE request_id=? ORDER BY slot",
            (request,)).fetchall()
        self.assertEqual([tuple(row) for row in slots], [(1, "r1"), (2, "r2"), (3, "r3")])

    def test_question_priority_rejects_vocabulary_of_another_group(self):
        request = workflow.create(self.store, self.source, {"question_budget": 1})
        workflow.claim_start(self.store, request)
        dictionary = self.root / "vocab.json"
        dictionary.write_text(json.dumps({"group": "other", "terms": ["Лисицын"]}), encoding="utf-8")
        recording = self.make_recording(vocab_path=dictionary, review=[
            {"id": "r1", "status": "open", "text": "лисицын", "reasons": ["overlap"]},
            {"id": "r2", "status": "open", "text": "слово", "reasons": ["voice"]},
        ])
        self.attach_recording(request, recording)
        workflow.observe(self.store, request, {"state": "done", "recording_id": recording})
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)):
            result = core.workflow_questions(request)
        self.assertEqual([q["id"] for q in result["questions"]], ["r2"])

    def test_one_start_through_worker_client_and_status(self):
        dbpath = self.root / "state.sqlite3"
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(dbpath)), \
             mock.patch("core.launch", side_effect=lambda *args, **kwargs: kwargs["job_id"]) as launch:
            started = core.start_workflow(self.source, {"require_conspect": True})
            initial = launch.call_args.kwargs["initial_state"]
            self.assertEqual(initial["workflow_request_id"], started["request_id"])
            layout = recordings.document_layout(self.source, "")
            layout["root"].mkdir()
            root_id, paths = recordings.prepare_new_layout(self.store, layout["root"], layout["paths"])
            status = mock.Mock()
            status.data = initial
            target = {"root_id": root_id, "paths": paths, "context": initial["recording_context"]}
            data = {"file": str(self.source), "duration": "00:00:01", "speakers": ["Спикер 1"],
                    "quality": {}, "review": [], "review_done": False,
                    "segments": [{"start": 0, "end": 1, "speaker": "Спикер 1",
                                  "words": [{"w": "слово", "s": 0, "e": 1}]}]}
            saved = worker._save_worker_result(data, self.source, status, target, None, None)
            with mock.patch("core.job_status", return_value={"state": "done", **saved}):
                before = core.workflow_status(started["request_id"])
            self.assertEqual(before["readiness"]["execution"], "waiting_model")
            part = core.workflow_model_part(started["request_id"], 0)
            answer = {"source_revision": part["task"]["source_revision"], "sections": [{
                "text": "Итог.", "evidence": [part["task"]["words"][0]["word_id"]]}]}
            self.assertEqual(core.workflow_model_part_result(started["request_id"], 0, answer)["state"], "completed")
            after = core.workflow_status(started["request_id"])
            self.assertEqual(after["readiness"]["execution"], "completed")
            self.assertEqual(after["readiness"]["human_verification"], "none")

    def test_worker_commit_moves_asr_run_to_processed_atomically(self):
        request = workflow.create(self.store, self.source, {"require_conspect": True})
        workflow.claim_start(self.store, request)
        before = workflow.get(self.store, request)
        layout = recordings.document_layout(self.source, "")
        layout["root"].mkdir()
        root_id, paths = recordings.prepare_new_layout(self.store, layout["root"], layout["paths"])
        status = mock.Mock()
        status.data = {"workflow_request_id": request}
        target = {"root_id": root_id, "paths": paths, "context": before["context"]}
        data = {"file": str(self.source), "duration": "00:00:01", "speakers": ["Спикер 1"],
                "quality": {}, "review": [], "review_done": False,
                "segments": [{"start": 0, "end": 1, "speaker": "Спикер 1",
                              "words": [{"w": "слово", "s": 0, "e": 1}]}]}
        with mock.patch("recordings.open_store", side_effect=lambda: storage.open_store(self.root / "state.sqlite3")):
            worker._save_worker_result(data, self.source, status, target, None, None)
        saved = workflow.get(self.store, request)
        self.assertEqual(saved["state"], "processed")
        self.assertEqual(saved["runs"][0]["state"], "completed")


if __name__ == "__main__":
    unittest.main()
