"""Подтверждение имён кластеров на локальной странице; только синтетические записи."""
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_DATA = tempfile.mkdtemp(prefix="rt-speaker-review-data-")
atexit.register(shutil.rmtree, _DATA, ignore_errors=True)
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _DATA

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_record as DB  # noqa: E402
import recordings  # noqa: E402
import review_page  # noqa: E402
import review_pack  # noqa: E402
import storage  # noqa: E402
import transcript  # noqa: E402


class SpeakerNamesReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="speaker-names-review-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.json_path, self.md_path, self.recording_id = DB.new_record(self, {
            "duration": "00:00:10",
            "speakers": ["Тест-А", "Спикер 2"],
            "speaker_labels": ["Спикер 1", "Спикер 2"],
            "speaker_names": {"Спикер 1": "Тест-А"},
            "names_source": "voices",
            "names_confirmed": False,
            "segments": [
                {"speaker": "Тест-А", "label": "Спикер 1", "start": 0.0, "end": 2.0, "text": "Первая фраза.",
                 "inserts": [{"speaker": "Спикер 2", "label": "Спикер 2", "t": 1.0, "text": "Вставка."}]},
                {"speaker": "Спикер 2", "label": "Спикер 2", "start": 3.0, "end": 7.0, "text": "Вторая фраза."},
                {"speaker": "Тест-А", "label": "Спикер 1", "start": 8.0, "end": 9.0, "text": "Ещё фраза."},
            ],
            "review": [],
            "edits": [],
        }, root, "synthetic")
        self.manifest = {"source_revision": transcript.load(self.json_path)["source_revision"], "items": [
            {"id": "r1", "speaker": "Тест-А", "t1": 0.5, "clip": "clips/r1.mp3"},
            {"id": "r2", "speaker": "Спикер 2", "t1": 4.0, "clip": "clips/r2.mp3"},
        ]}
        self.participant = DB.participant_of(self.json_path)

    def payload(self):
        return review_page.speaker_names_payload(self.json_path, self.manifest)

    def apply_names(self, version, names, participant=None):
        return review_page.apply_speaker_names(self.json_path, {
            "version": version,
            "names": names,
            "participant": participant or self.participant,
        })

    def test_payload_orders_clusters_and_includes_samples_clips_and_hints(self):
        payload = self.payload()
        self.assertEqual([row["label"] for row in payload["speakers"]], ["Спикер 2", "Спикер 1"])
        by_label = {row["label"]: row for row in payload["speakers"]}
        self.assertEqual(by_label["Спикер 1"]["sample"], "Первая фраза.\nЕщё фраза.")
        self.assertEqual(by_label["Спикер 2"]["sample"], "Вставка.\nВторая фраза.")
        self.assertEqual(by_label["Спикер 1"]["clip"], "clips/r1.mp3")
        self.assertEqual(by_label["Спикер 2"]["clip"], "clips/r2.mp3")
        self.assertIn("Тест-А", by_label["Спикер 1"]["suggestions"])
        stale = review_page.speaker_names_payload(
            self.json_path, {**self.manifest, "source_revision": "stale"})
        self.assertTrue(all(row["clip"] is None for row in stale["speakers"]))

    def test_apply_explicit_names_unknown_label_and_retry_are_idempotent(self):
        version = self.payload()["version"]
        names = {"Спикер 1": "Спикер 1", "Спикер 2": "Тест-Б"}
        added = review_pack.add_participant(self.json_path, "Тест-Б")
        result = self.apply_names(version, names, added["user_id"])
        self.assertFalse(result["unchanged"])
        data = transcript.load(self.json_path)
        self.assertEqual(data["speaker_names"], names)
        self.assertEqual([segment["speaker"] for segment in data["segments"]],
                         ["Спикер 1", "Тест-Б", "Спикер 1"])
        self.assertEqual(data["segments"][0]["inserts"][0]["speaker"], "Тест-Б")
        self.assertTrue(data["names_confirmed"])
        self.assertEqual(data["names_source"], "rename")

        store, _ = recordings.open_for_document(self.json_path, readonly=True)
        try:
            current = store.get_current(self.recording_id)
            self.assertEqual(current["transcript"]["context"]["author_ref"]["user_id"], added["user_id"])
            self.assertEqual(current["transcript"]["context"]["author_ref"]["user_name_snapshot"], "Тест-Б")
            revision = current["transcript"]["revision"]
        finally:
            store.close()

        retry = self.apply_names(version, names, added["user_id"])
        self.assertTrue(retry["unchanged"])
        store, _ = recordings.open_for_document(self.json_path, readonly=True)
        try:
            self.assertEqual(store.get_current(self.recording_id)["transcript"]["revision"], revision)
        finally:
            store.close()

    def test_duplicate_names_on_distinct_clusters_are_allowed(self):
        version = self.payload()["version"]
        result = self.apply_names(version, {"Спикер 1": "Тест-А", "Спикер 2": "Тест-А"})
        self.assertFalse(result["unchanged"])
        self.assertEqual(transcript.load(self.json_path)["speaker_names"],
                         {"Спикер 1": "Тест-А", "Спикер 2": "Тест-А"})

    def test_rejects_partial_empty_stale_and_unknown_participant_without_write(self):
        version = self.payload()["version"]
        initial = transcript.load(self.json_path)
        with self.assertRaisesRegex(ValueError, "каждого говорящего"):
            self.apply_names(version, {"Спикер 2": "Тест-Б"})
        with self.assertRaisesRegex(ValueError, "пустое"):
            self.apply_names(version, {"Спикер 1": "Тест-А", "Спикер 2": " "})
        for bad_name in ("Тест-Б\nНовый", "Т" * 81):
            with self.subTest(bad_name=bad_name), self.assertRaisesRegex(ValueError, "недопустимые"):
                self.apply_names(version, {"Спикер 1": "Тест-А", "Спикер 2": bad_name})
        with self.assertRaisesRegex(ValueError, "неизвестная метка"):
            self.apply_names(version, {"Спикер 1": "Тест-А", "чужая метка": "Тест-Б"})
        with self.assertRaises(storage.Refused):
            self.apply_names(version, {"Спикер 1": "Тест-А", "Спикер 2": "Тест-Б"}, "not-a-user")
        self.assertEqual(transcript.load(self.json_path)["source_revision"], initial["source_revision"])

        changed = transcript.load(self.json_path)
        changed["segments"][0]["text"] = "Изменённая фраза."
        DB.put(self.json_path, changed)
        current = transcript.load(self.json_path)
        with self.assertRaisesRegex(ValueError, "версия стенограммы изменилась"):
            self.apply_names(version, {"Спикер 1": "Тест-А", "Спикер 2": "Тест-Б"})
        self.assertEqual(transcript.load(self.json_path)["source_revision"], current["source_revision"])


if __name__ == "__main__":
    unittest.main()
