import copy
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import storage


def uid():
    return str(uuid.uuid4())


def text():
    return {"segments": [{"segment_id": "s1", "speaker": None,
                          "words": [{"word_id": "w1", "w": "пример"}]}]}


def review():
    return {"review": [{"id": "r1", "status": "open"}]}


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="p1a-", dir=os.environ["TEMP"])
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.store = storage.initialize(self.path)
        self.user = self.store.create_user("")
        self.installation = uid()
        self.store.bind_installation(self.installation, self.user)
        self.ctx = self.store.capture_context(self.installation, "human")
        self.recording = uid()
        self.op = uid()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def create(self):
        return self.store.create_recording(self.recording, "synthetic/tag1", text(), review(),
                                           self.op, self.ctx)

    def test_replay_and_historical_name(self):
        first = self.create()
        self.store.rename_user(self.user, "Новое имя")
        self.assertEqual(first, self.create())
        old = self.store.get_revision(self.recording, "transcript", 1)
        self.assertEqual(old["context"]["author_ref"],
                         {"user_id": self.user, "user_name_snapshot": ""})
        new_ctx = self.store.capture_context(self.installation, "human")
        with self.assertRaises(storage.Conflict):
            self.store.create_recording(self.recording, "synthetic/tag1", text(), review(),
                                        self.op, new_ctx)
        self.assertEqual(self.store.list_revisions(self.recording, "transcript"), [1])

    def test_v5_stores_compressed_payload_and_checks_summary(self):
        self.create()
        row = self.store.db.execute("SELECT payload, payload_hash, list_summary FROM review_revisions").fetchone()
        raw = storage.unpack_field(row["payload"], max_raw_size=storage.MAX_FIELD_BYTES,
                                   max_blob_size=storage.MAX_FIELD_BLOB_BYTES)
        self.assertEqual(json.loads(raw), review())
        self.assertEqual(hashlib.sha256(raw).hexdigest(), row["payload_hash"])
        summary = json.loads(row["list_summary"])
        self.assertEqual(summary, {"summary_version": 1, "open": 1, "unresolved": 1, "total": 1})
        summary.update(open=0)
        self.store.db.execute("UPDATE review_revisions SET list_summary=?", (json.dumps(summary),))
        with self.assertRaisesRegex(storage.StorageError, "summary mismatch"):
            storage.validate_copy(self.path, live=True)

    def test_limit_refusal_preserves_previous_revision_and_operation(self):
        self.create()
        operation = uid()
        changed = {**text(), "title": "проба" * 256}
        with mock.patch.object(storage, "MAX_FIELD_BYTES", 512):
            with self.assertRaisesRegex(storage.StorageError, "512"):
                self.store.commit_change(self.recording, {"source_revision": 1, "review_revision": 1}, operation,
                                         self.ctx, transcript=changed, review=review())
        self.assertEqual(self.store.get_current(self.recording)["transcript"]["payload"], text())
        self.assertEqual(self.store.list_revisions(self.recording, "review"), [1])
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM operations WHERE operation_id=?", (operation,)).fetchone())

    def test_names_and_automatic_initiator(self):
        other = self.store.create_user("")
        self.assertNotEqual(self.user, other)
        model = self.store.capture_context(self.installation, "model")
        self.assertIsNone(model["author_ref"]["user_id"])
        self.assertEqual(model["initiated_by"]["user_id"], self.user)
        self.store.bind_installation(self.installation, other)
        self.assertEqual(model["initiated_by"]["user_id"], self.user)
        self.assertEqual(self.store.capture_context(self.installation, "human")["author_ref"]["user_id"], other)
        forged = copy.deepcopy(model)
        forged["author_ref"] = model["initiated_by"]
        with self.assertRaises(ValueError):
            self.store.create_recording(self.recording, "tag", text(), review(), self.op, forged)

    def test_identical_nonempty_names_are_not_identity(self):
        first = self.store.create_user("тёзка")
        second = self.store.create_user("тёзка")
        self.assertNotEqual(first, second)
        self.store.bind_installation(self.installation, first)
        first_ref = self.store.capture_context(self.installation, "human")["author_ref"]
        self.store.bind_installation(self.installation, second)
        second_ref = self.store.capture_context(self.installation, "human")["author_ref"]
        self.assertEqual(first_ref["user_name_snapshot"], second_ref["user_name_snapshot"])
        self.assertNotEqual(first_ref["user_id"], second_ref["user_id"])

    def test_answers_and_atomic_apply_preserve_authors(self):
        """План Р: ответ — строка review_answers со своим автором (ревизии разбора не создаёт), применение —
        ревизия с автором применившего."""
        self.create()
        sent = self.store.submit_review_answers(self.recording, [{
            "place_key": "r1", "place_uid": uid(), "pack_version": "20261209000000-abcdef", "card_rev": 1, "card_fp": "{}",
            "source": "local", "payload": {"kind": "free", "text": "да"}}], uid(), self.ctx)
        self.assertEqual(self.store.list_revisions(self.recording, "review"), [1])
        r = review()
        other = self.store.create_user("Другой")
        self.store.bind_installation(self.installation, other)
        applier = self.store.capture_context(self.installation, "human")
        t = text()
        t["segments"][0]["words"][0]["w"] = "исправлено"
        r["review"][0]["status"] = "resolved"
        result = self.store.commit_change(
            self.recording, {"source_revision": 1, "review_revision": 1}, uid(), applier,
            transcript=t, review=r)
        self.assertEqual((result["source_revision"], result["review_revision"]), (2, 2))
        saved = self.store.get_revision(self.recording, "review", 2)
        self.assertEqual(saved["source_revision"], 2)
        row = next(x for x in self.store.review_answer_rows(self.recording) if x["answer_id"] == sent["answer_ids"][0])
        self.assertEqual(row["author_user_id"], self.user)
        self.assertEqual(saved["context"]["author_ref"]["user_id"], other)
        self.assertEqual(self.store.get_revision(self.recording, "transcript", 1)["payload"], text())

    def test_stale_and_reused_operation_have_no_effect(self):
        self.create()
        versions = {"source_revision": 1, "review_revision": 1}
        op = uid()
        saved = self.store.commit_change(self.recording, versions, op, self.ctx, review=review())
        self.assertEqual(saved, self.store.commit_change(self.recording, versions, op, self.ctx, review=review()))
        changed = review()
        changed["review_done"] = True
        with self.assertRaises(storage.Conflict):
            self.store.commit_change(self.recording, versions, op, self.ctx, review=changed)
        with self.assertRaises(storage.Conflict):
            self.store.commit_change(self.recording, versions, uid(), self.ctx, review=changed)
        self.assertEqual(self.store.list_revisions(self.recording, "review"), [1, 2])

    def test_invalid_snapshots_and_source_requires_review(self):
        self.create()
        versions = {"source_revision": 1, "review_revision": 1}
        with self.assertRaises(ValueError):
            self.store.commit_change(self.recording, versions, uid(), self.ctx, transcript=text())
        invalid = text()
        invalid["segments"][0]["words"].append(invalid["segments"][0]["words"][0])
        with self.assertRaises(ValueError):
            self.store.commit_change(self.recording, versions, uid(), self.ctx,
                                     transcript=invalid, review=review())
        with self.assertRaises(ValueError):
            self.store.commit_change(self.recording, versions, uid(), self.ctx, review={"segments": []})
        self.assertEqual(self.store.list_revisions(self.recording, "transcript"), [1])

    def test_existing_database_and_unknown_schema(self):
        self.store.close()
        with self.assertRaises(FileExistsError):
            storage.initialize(self.path)
        for version in (storage.SCHEMA_VERSION - 1, 999):
            with self.subTest(version=version):
                db = sqlite3.connect(self.path)
                try:
                    db.execute("UPDATE store_meta SET schema_version=?", (version,))
                    db.commit()
                    with self.assertRaisesRegex(storage.UnsupportedSchema, "Несовместимая схема"):
                        storage.open_store(self.path)
                    self.assertEqual(db.execute("SELECT schema_version FROM store_meta").fetchone()[0], version)
                finally:
                    db.close()
        self.store = storage.initialize(Path(self.temp.name) / "other.sqlite3")

    def test_corruption_detected_and_no_create_on_open(self):
        self.create()
        self.store.db.execute("UPDATE transcript_revisions SET payload='{}' WHERE recording_id=?",
                              (self.recording,))
        with self.assertRaises(storage.StorageError):
            self.store.get_revision(self.recording, "transcript", 1)
        missing = Path(self.temp.name) / "missing.sqlite3"
        with self.assertRaises(storage.StorageError):
            storage.open_store(missing)
        self.assertFalse(missing.exists())

    def test_invalid_stored_json_is_a_storage_error(self):
        self.create()
        raw = b"{bad json"
        self.store.db.execute("UPDATE transcript_revisions SET payload=?, payload_hash=? WHERE recording_id=?",
                              (storage.pack_field(raw, max_raw_size=1024, max_blob_size=1024),
                               hashlib.sha256(raw).hexdigest(), self.recording))
        with self.assertRaises(storage.StorageError):
            self.store.get_revision(self.recording, "transcript", 1)
        with self.assertRaises(storage.StorageError):
            self.store.get_current(self.recording)
        with self.assertRaises(storage.StorageError):
            storage.validate_copy(self.path)

    def test_failure_rolls_back_both_revisions_and_operation(self):
        self.create()
        self.store.db.execute("""CREATE TRIGGER inject_failure BEFORE INSERT ON review_revisions
                                 BEGIN SELECT RAISE(ABORT, 'injected'); END""")
        op = uid()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.commit_change(self.recording, {"source_revision": 1, "review_revision": 1},
                                     op, self.ctx, transcript=text(), review=review())
        self.assertEqual(self.store.list_revisions(self.recording, "transcript"), [1])
        self.assertEqual(self.store.list_revisions(self.recording, "review"), [1])
        self.assertIsNone(self.store.db.execute(
            "SELECT 1 FROM operations WHERE operation_id=?", (op,)).fetchone())
        self.assertEqual(self.store.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.store.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_recording_heads_are_foreign_keys(self):
        self.create()
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store._transaction():
                self.store.db.execute("UPDATE recordings SET source_revision=999 WHERE recording_id=?",
                                      (self.recording,))
        self.assertEqual(self.store.db.execute(
            "SELECT source_revision FROM recordings WHERE recording_id=?", (self.recording,)).fetchone()[0], 1)

    def test_snapshot_author_references_must_exist(self):
        self.create()
        r = review()
        r["review"][0]["author_ref"] = {"user_id": uid(), "user_name_snapshot": "ник"}
        with self.assertRaises(ValueError):
            self.store.commit_change(self.recording, {"source_revision": 1, "review_revision": 1},
                                     uid(), self.ctx, review=r)
        self.assertEqual(self.store.list_revisions(self.recording, "review"), [1])

    def test_replay_after_reopen(self):
        self.create()
        self.store.close()
        self.store = storage.open_store(self.path)
        self.store.rename_user(self.user, "Изменён")
        self.assertEqual(self.create()["source_revision"], 1)
        self.assertEqual(self.store.get_revision(self.recording, "transcript", 1)
                         ["context"]["author_ref"]["user_name_snapshot"], "")

    def test_read_consistent_current_pair(self):
        self.create()
        current = self.store.get_current(self.recording)
        self.assertEqual(current["transcript"]["revision"], 1)
        self.assertEqual(current["review"]["source_revision"], 1)
        self.assertEqual(current["transcript"]["payload"], text())

    def test_rejects_unknown_question_word_and_stale_answer_version(self):
        self.create()
        versions = {"source_revision": 1, "review_revision": 1}
        bad = {"review": [{"id": "r1"}], "questions": [{"id": "r1", "word_ids": ["missing"]}]}
        with self.assertRaises(ValueError):
            self.store.commit_change(self.recording, versions, uid(), self.ctx, review=bad)
        bad = {"review": [{"id": "r1"}], "question_version": "v2",
               "answers": {"r1": {"id": "r1", "version": "v1"}}}
        with self.assertRaises(ValueError):
            self.store.commit_change(self.recording, versions, uid(), self.ctx, review=bad)
        self.assertEqual(self.store.list_revisions(self.recording, "review"), [1])


if __name__ == "__main__":
    unittest.main()
