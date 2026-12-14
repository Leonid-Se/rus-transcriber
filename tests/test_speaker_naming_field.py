"""Поле стенограммы `speaker_naming` (PR 1 плана «кто на записи»): приём и хранение, без поведения."""
import atexit
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

if "paths" not in sys.modules:   # папка данных — временная ДО первого импорта программы (test_data_safety)
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-naming-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)

import documents
import paths
import recordings
import storage
import transcript

NAMING = {"Спикер 1": {"name": "Анна", "source": "form", "confirmed": False, "revision": 3},
          "Спикер 2": {"name": "Неизвестный 1", "source": "human", "confirmed": True,
                       "revision": 4, "unknown": True}}


class SpeakerNamingFieldTests(unittest.TestCase):
    def test_field_is_in_storage_and_worker_lists(self):
        self.assertIn("speaker_naming", storage.TRANSCRIPT_FIELDS)
        self.assertIn("speaker_naming", recordings._TRANSCRIPT_FIELDS)
        self.assertIn("speaker_naming", recordings._WORKER_FIELDS)

    def test_snapshot_accepts_valid_and_old_transcripts(self):
        storage._snapshot({"speakers": ["Спикер 1"], "speaker_naming": copy.deepcopy(NAMING)},
                          storage.TRANSCRIPT_FIELDS)
        storage._snapshot({"speakers": ["Спикер 1"]}, storage.TRANSCRIPT_FIELDS)

    def test_snapshot_rejects_bad_values(self):
        bad = [
            "x", {"Спикер 1": "Анна"},
            {"Спикер 1": {"name": "", "source": "form", "confirmed": False}},
            {"Спикер 1": {"name": "А", "source": "magic", "confirmed": False}},
            {"Спикер 1": {"name": "А", "source": "form", "confirmed": "no"}},
            {"Спикер 1": {"name": "А", "source": "form", "confirmed": False, "extra": 1}},
            {"Спикер 1": {"name": "А", "source": "form", "confirmed": False, "revision": -1}},
            {"Спикер 1": {"name": "А", "source": "form", "confirmed": False, "revision": True}},
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                storage._snapshot({"speaker_naming": value}, storage.TRANSCRIPT_FIELDS)

    def test_worker_result_passes_field_to_transcript(self):
        data = {"file": "s.wav", "duration": "00:00:01", "speakers": ["Спикер 1"],
                "speaker_naming": copy.deepcopy(NAMING),
                "segments": [{"start": 0.0, "end": 1.0, "speaker": "Спикер 1", "text": "тест",
                              "words": [{"w": "тест", "s": 0.0, "e": 0.5}]}]}
        _, transcript, _ = recordings.snapshots_from_worker(data, str(uuid.uuid4()))
        self.assertEqual(transcript["speaker_naming"], NAMING)
        data.pop("speaker_naming")
        _, transcript, _ = recordings.snapshots_from_worker(data, str(uuid.uuid4()))
        self.assertNotIn("speaker_naming", transcript)

    def test_public_transcript_has_field_only_when_present(self):
        base = {"speakers": ["Спикер 1"], "speaker_names": {}}
        self.assertNotIn("speaker_naming", documents._public_transcript(base))
        public = documents._public_transcript({**base, "speaker_naming": copy.deepcopy(NAMING)})
        self.assertEqual(public["speaker_naming"], NAMING)
        with self.assertRaises(ValueError):
            documents._public_transcript({**base, "speaker_naming": {"a": {"name": "x"}}})


class SpeakerNamingRenameTests(unittest.TestCase):
    def test_rename_updates_speaker_naming_name_only(self):
        """Шаг A плана исправлений: rename обновляет name в speaker_naming по текущему speaker_names —
        публичный JSON не уносит устаревшее имя рядом с новым. source/confirmed/unknown и записи без
        переименования не меняются; вставка в MD остаётся отдельной строкой."""
        with tempfile.TemporaryDirectory(prefix="naming-", dir=os.environ["TEMP"]) as base_text:
            base = Path(base_text)
            root = base / "documents"
            root.mkdir()
            db = base / "state.sqlite3"
            store = storage.initialize(db)
            try:
                user = store.create_user("ник")
                installation = str(uuid.uuid4())
                store.bind_installation(installation, user)
                ctx = store.capture_context(installation, "human")
                root_id = store.register_root(root)
                recording = str(uuid.uuid4())
                source = {
                    "speakers": ["Спикер 1", "Спикер 2"],
                    "speaker_names": {"Спикер 1": "Анна"},
                    "names_source": "voices", "names_confirmed": False,
                    "speaker_naming": {
                        "Спикер 1": {"name": "Анна", "source": "voice", "confirmed": False},
                        "Спикер 2": {"name": "Неизвестный 1", "source": "human", "confirmed": True,
                                     "unknown": True}},
                    "segments": [
                        {"segment_id": "s1", "speaker": "Спикер 1", "label": "Спикер 1",
                         "start": 10, "end": 20, "text": "привет",
                         "words": [{"word_id": "w1", "w": "привет", "s": 10, "e": 11}],
                         "inserts": [{"t": 12.5, "speaker": "Спикер 2", "label": "Спикер 2",
                                      "text": "угу"}]},
                        {"segment_id": "s2", "speaker": "Спикер 2", "label": "Спикер 2",
                         "start": 21, "end": 22, "text": "да",
                         "words": [{"word_id": "w2", "w": "да", "s": 21, "e": 21.5}]}]}
                store.create_recording_with_document(
                    recording, "tag", source, {"review": []}, str(uuid.uuid4()), ctx,
                    root_id=root_id, generated_at="now")
                documents.materialize_pending(store, root_id, root)
                current_paths = documents.current_paths(recording)
                json_path, md_path = root / current_paths["json"], root / current_paths["md"]
                with mock.patch.object(paths, "STATE_DB", db):
                    renamed, unknown = transcript.rename(json_path, md_path, {"Анна": "Вера"})
                self.assertEqual(unknown, [])
                self.assertEqual(renamed["speaker_names"], {"Спикер 1": "Вера"})
                self.assertEqual(renamed["speaker_naming"], {
                    "Спикер 1": {"name": "Вера", "source": "voice", "confirmed": False},
                    "Спикер 2": {"name": "Неизвестный 1", "source": "human", "confirmed": True,
                                 "unknown": True}})
                payload = store.get_current(recording)["transcript"]["payload"]
                self.assertEqual(payload["speaker_naming"]["Спикер 1"],
                                 {"name": "Вера", "source": "voice", "confirmed": False})
                revision = recordings.document_binding(store, recording)["document_revision"]
                public = json.loads(store.get_document(recording, revision)["json"])["transcript"]
                self.assertEqual(public["speaker_names"]["Спикер 1"], "Вера")
                self.assertEqual(public["speaker_naming"]["Спикер 1"]["name"], "Вера")
                self.assertIn("_[поверх — 00:00:12, Спикер 2: «угу»]_",
                              md_path.read_text(encoding="utf-8"))
            finally:
                store.close()

    def test_rename_updates_naming_label_absent_from_speaker_names(self):
        """Метка есть в speaker_naming, но до rename отсутствует в speaker_names (имя дал голос,
        в speaker_names оно не попало): после переименования этой метки name в speaker_naming —
        новое имя, source/confirmed/revision прежние; метка без переименования сохраняет имя."""
        with tempfile.TemporaryDirectory(prefix="naming-", dir=os.environ["TEMP"]) as base_text:
            base = Path(base_text)
            root = base / "documents"
            root.mkdir()
            db = base / "state.sqlite3"
            store = storage.initialize(db)
            try:
                user = store.create_user("ник")
                installation = str(uuid.uuid4())
                store.bind_installation(installation, user)
                ctx = store.capture_context(installation, "human")
                root_id = store.register_root(root)
                recording = str(uuid.uuid4())
                source = {
                    "speakers": ["Спикер 1", "Спикер 2"],
                    "speaker_names": {"Спикер 1": "Анна"},   # Спикер 2 здесь нет до rename
                    "names_source": "voices", "names_confirmed": False,
                    "speaker_naming": {
                        "Спикер 1": {"name": "Анна", "source": "voice", "confirmed": False},
                        "Спикер 2": {"name": "Глеб", "source": "voice", "confirmed": False,
                                     "revision": 7}},
                    "segments": [
                        {"segment_id": "s1", "speaker": "Спикер 1", "label": "Спикер 1",
                         "start": 10, "end": 20, "text": "привет",
                         "words": [{"word_id": "w1", "w": "привет", "s": 10, "e": 11}]},
                        {"segment_id": "s2", "speaker": "Спикер 2", "label": "Спикер 2",
                         "start": 21, "end": 22, "text": "да",
                         "words": [{"word_id": "w2", "w": "да", "s": 21, "e": 21.5}]}]}
                store.create_recording_with_document(
                    recording, "tag", source, {"review": []}, str(uuid.uuid4()), ctx,
                    root_id=root_id, generated_at="now")
                documents.materialize_pending(store, root_id, root)
                current_paths = documents.current_paths(recording)
                json_path, md_path = root / current_paths["json"], root / current_paths["md"]
                with mock.patch.object(paths, "STATE_DB", db):
                    renamed, unknown = transcript.rename(json_path, md_path, {"Спикер 2": "Вера"})
                self.assertEqual(unknown, [])
                self.assertEqual(renamed["speaker_names"], {"Спикер 1": "Анна", "Спикер 2": "Вера"})
                self.assertEqual(renamed["speaker_naming"], {
                    "Спикер 1": {"name": "Анна", "source": "voice", "confirmed": False},
                    "Спикер 2": {"name": "Вера", "source": "voice", "confirmed": False, "revision": 7}})
                payload = store.get_current(recording)["transcript"]["payload"]
                self.assertEqual(payload["speaker_naming"]["Спикер 2"],
                                 {"name": "Вера", "source": "voice", "confirmed": False, "revision": 7})
                revision = recordings.document_binding(store, recording)["document_revision"]
                public = json.loads(store.get_document(recording, revision)["json"])["transcript"]
                self.assertEqual(public["speaker_naming"]["Спикер 2"]["name"], "Вера")
            finally:
                store.close()

    def test_rename_by_naming_name_without_speaker_names_entry(self):
        """Переименование по уже данному имени из speaker_naming, когда метки нет в speaker_names:
        ключ mapping разрешается в метку — сегмент получает новое имя, speaker_naming обновляется
        (провенанс прежний), служебного ключа-имени в speaker_names нет."""
        with tempfile.TemporaryDirectory(prefix="naming-", dir=os.environ["TEMP"]) as base_text:
            base = Path(base_text)
            root = base / "documents"
            root.mkdir()
            db = base / "state.sqlite3"
            store = storage.initialize(db)
            try:
                user = store.create_user("ник")
                installation = str(uuid.uuid4())
                store.bind_installation(installation, user)
                ctx = store.capture_context(installation, "human")
                root_id = store.register_root(root)
                recording = str(uuid.uuid4())
                source = {
                    "speakers": ["Спикер 1", "Спикер 2"],
                    "speaker_names": {"Спикер 1": "Анна"},   # Спикер 2 здесь нет до rename
                    "names_source": "voices", "names_confirmed": False,
                    "speaker_naming": {
                        "Спикер 1": {"name": "Анна", "source": "voice", "confirmed": False},
                        "Спикер 2": {"name": "Глеб", "source": "voice", "confirmed": False,
                                     "revision": 7}},
                    "segments": [
                        {"segment_id": "s1", "speaker": "Спикер 1", "label": "Спикер 1",
                         "start": 10, "end": 20, "text": "привет",
                         "words": [{"word_id": "w1", "w": "привет", "s": 10, "e": 11}]},
                        {"segment_id": "s2", "speaker": "Спикер 2", "label": "Спикер 2",
                         "start": 21, "end": 22, "text": "да",
                         "words": [{"word_id": "w2", "w": "да", "s": 21, "e": 21.5}]}]}
                store.create_recording_with_document(
                    recording, "tag", source, {"review": []}, str(uuid.uuid4()), ctx,
                    root_id=root_id, generated_at="now")
                documents.materialize_pending(store, root_id, root)
                current_paths = documents.current_paths(recording)
                json_path, md_path = root / current_paths["json"], root / current_paths["md"]
                with mock.patch.object(paths, "STATE_DB", db):
                    renamed, unknown = transcript.rename(json_path, md_path, {"Глеб": "Вера"})
                self.assertEqual(unknown, [])
                self.assertNotIn("Глеб", renamed["speaker_names"])
                self.assertEqual(renamed["speaker_names"], {"Спикер 1": "Анна", "Спикер 2": "Вера"})
                self.assertEqual(renamed["segments"][1]["speaker"], "Вера")
                self.assertEqual(renamed["speaker_naming"]["Спикер 2"],
                                 {"name": "Вера", "source": "voice", "confirmed": False, "revision": 7})
                payload = store.get_current(recording)["transcript"]["payload"]
                self.assertEqual(payload["speaker_naming"]["Спикер 2"]["name"], "Вера")
                self.assertNotIn("Глеб", payload["speaker_names"])
                revision = recordings.document_binding(store, recording)["document_revision"]
                public = json.loads(store.get_document(recording, revision)["json"])["transcript"]
                self.assertEqual(public["speaker_naming"]["Спикер 2"]["name"], "Вера")
                self.assertNotIn("Глеб", public["speaker_names"])
            finally:
                store.close()

    def _run_rename(self, naming, mapping):
        """rename поверх двух сегментов (Спикер 1/Спикер 2) без записей в speaker_names."""
        with tempfile.TemporaryDirectory(prefix="naming-", dir=os.environ["TEMP"]) as base_text:
            base = Path(base_text)
            root = base / "documents"
            root.mkdir()
            db = base / "state.sqlite3"
            store = storage.initialize(db)
            try:
                user = store.create_user("ник")
                installation = str(uuid.uuid4())
                store.bind_installation(installation, user)
                ctx = store.capture_context(installation, "human")
                root_id = store.register_root(root)
                recording = str(uuid.uuid4())
                source = {
                    "speakers": ["Спикер 1", "Спикер 2"],
                    "speaker_names": {},
                    "names_source": "voices", "names_confirmed": False,
                    "speaker_naming": naming,
                    "segments": [
                        {"segment_id": "s1", "speaker": "Спикер 1", "label": "Спикер 1",
                         "start": 10, "end": 20, "text": "привет",
                         "words": [{"word_id": "w1", "w": "привет", "s": 10, "e": 11}]},
                        {"segment_id": "s2", "speaker": "Спикер 2", "label": "Спикер 2",
                         "start": 21, "end": 22, "text": "да",
                         "words": [{"word_id": "w2", "w": "да", "s": 21, "e": 21.5}]}]}
                store.create_recording_with_document(
                    recording, "tag", source, {"review": []}, str(uuid.uuid4()), ctx,
                    root_id=root_id, generated_at="now")
                documents.materialize_pending(store, root_id, root)
                current_paths = documents.current_paths(recording)
                json_path, md_path = root / current_paths["json"], root / current_paths["md"]
                with mock.patch.object(paths, "STATE_DB", db):
                    renamed, unknown = transcript.rename(json_path, md_path, mapping)
                payload = store.get_current(recording)["transcript"]["payload"]
                revision = recordings.document_binding(store, recording)["document_revision"]
                public = json.loads(store.get_document(recording, revision)["json"])["transcript"]
                return renamed, unknown, payload, public
            finally:
                store.close()

    def test_naming_name_shadowing_a_label_does_not_steal_its_rename(self):
        """Второй круг приёмки: speaker_naming[Спикер 1].name == «Спикер 2» (имя — тень чужой метки),
        а mapping переименовывает метку «Спикер 2»: переименована вторая метка, первая без изменений,
        ключ-метка не разрешается через чужие speaker_naming-имена."""
        naming = {"Спикер 1": {"name": "Спикер 2", "source": "voice", "confirmed": False},
                  "Спикер 2": {"name": "Глеб", "source": "voice", "confirmed": False, "revision": 7}}
        renamed, unknown, payload, public = self._run_rename(naming, {"Спикер 2": "Вера"})
        self.assertEqual(unknown, [])
        self.assertEqual([s["speaker"] for s in renamed["segments"]], ["Спикер 1", "Вера"])
        self.assertEqual(renamed["speaker_naming"]["Спикер 2"],
                         {"name": "Вера", "source": "voice", "confirmed": False, "revision": 7})
        self.assertEqual(renamed["speaker_naming"]["Спикер 1"]["name"], "Спикер 2")
        self.assertEqual(payload["speaker_naming"], renamed["speaker_naming"])
        self.assertEqual(public["speaker_naming"]["Спикер 2"]["name"], "Вера")
        self.assertEqual(public["speaker_naming"]["Спикер 1"]["name"], "Спикер 2")

    def test_naming_name_shared_by_two_labels_is_not_resolved(self):
        """Одно имя у двух меток в speaker_naming: ключ не разрешается молча в первую метку —
        ни один сегмент этим ключом не переименован, имя видно в unknown вызывающему."""
        naming = {"Спикер 1": {"name": "Глеб", "source": "voice", "confirmed": False},
                  "Спикер 2": {"name": "Глеб", "source": "voice", "confirmed": False, "revision": 7}}
        renamed, unknown, payload, public = self._run_rename(naming, {"Глеб": "Вера"})
        self.assertEqual(unknown, ["Глеб"])
        self.assertEqual([s["speaker"] for s in renamed["segments"]], ["Спикер 1", "Спикер 2"])
        self.assertEqual(renamed["speaker_naming"], naming)
        self.assertEqual(payload["speaker_naming"], naming)
        self.assertEqual(public["speaker_naming"], naming)


if __name__ == "__main__":
    unittest.main()
