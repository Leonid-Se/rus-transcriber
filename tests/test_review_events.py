"""События карточек хранятся отдельно. Ревизия разбора пишется при изменении прослушанных отрезков."""
import atexit
import copy
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-review-events-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import test_pause_buttons_short_answers as six  # noqa: E402

core_apply = six.core_apply
recordings = six.recordings
review_pack = six.review_pack
files = six.files
import storage  # noqa: E402
import db_record  # noqa: E402
import review_answers  # noqa: E402

SESSION = "page-session-1"


def head(jp):
    store, binding = recordings.open_for_document(jp, readonly=True)
    try:
        current = store.get_current(binding["recording_id"])
        rows = store.review_events(binding["recording_id"])
        return {"review_revision": current["review"]["revision"], "payload": current["review"]["payload"],
                "table": rows, "db": Path(store.path), "recording_id": binding["recording_id"]}
    finally:
        store.close()


class ReviewEvents(unittest.TestCase):
    def test_event_is_a_row_not_a_revision(self):
        """Показ и проигрывание — строки таблицы; номер ревизии разбора не растёт; повтор показа в сессии — нет."""
        with files() as (jp, _md, version):
            before = head(jp)
            self.assertEqual(before["table"], [])
            self.assertNotIn("interaction_events", before["payload"])
            self.assertTrue(review_pack.add_interaction_event(jp, "r1", version, "card_visible", SESSION)["stored"])
            self.assertTrue(review_pack.add_interaction_event(jp, "r1", version, "audio_play", SESSION)["stored"])
            again = review_pack.add_interaction_event(jp, "r1", version, "card_visible", SESSION)
            self.assertEqual(again, {"stored": False, "duplicate": True, "seq": 1})      # Р5: seq прежнего показа
            after = head(jp)
            self.assertEqual(after["review_revision"], before["review_revision"])
            self.assertEqual([(e["id"], e["type"], e["session"]) for e in after["table"]],
                             [("r1", "card_visible", SESSION), ("r1", "audio_play", SESSION)])
            self.assertNotIn("interaction_events", after["payload"])
            state = review_answers.read_pack_state(jp)
            self.assertEqual(state["interaction_events"], after["table"])
            self.assertEqual(storage.validate_copy(after["db"])["integrity"], "ok")

    def test_heard_change_writes_one_review_revision(self):
        """Прослушивание места: ревизия разбора с heard и строка события; повторное прослушивание — только строка."""
        with files() as (jp, _md, version):
            before = head(jp)
            review_pack.add_interaction_event(jp, "r1", version, "place_heard", SESSION)
            first = head(jp)
            self.assertEqual(first["review_revision"], before["review_revision"] + 1)
            self.assertEqual(first["payload"]["undo"]["review_pack"]["heard"], {"": [[1.0, 2.0]]})
            self.assertNotIn("interaction_events", first["payload"])
            review_pack.add_interaction_event(jp, "r1", version, "place_heard", SESSION)
            second = head(jp)
            self.assertEqual(second["review_revision"], first["review_revision"], "heard не изменился")
            self.assertEqual([e["type"] for e in second["table"]], ["place_heard", "place_heard"])

    def test_operation_replay_does_not_duplicate(self):
        """Повтор с тем же ключом операции: ни второй строки, ни второй ревизии разбора."""
        with files() as (jp, _md, version):
            store, binding = recordings.open_for_document(jp)
            try:
                rid = binding["recording_id"]
                current = store.get_current(rid)
                review = copy.deepcopy(current["review"]["payload"])
                review.setdefault("undo", {}).setdefault("review_pack", {})["heard"] = {"": [[0.0, 1.0]]}
                expected = {"source_revision": current["transcript"]["revision"],
                            "review_revision": current["review"]["revision"]}
                op, ctx = str(uuid.uuid4()), recordings.operation_context(store, "human")
                event = {"id": "r1", "type": "place_heard", "version": version}
                first = store.append_review_event(rid, event, op, ctx, expected_versions=expected, review=review)
                self.assertEqual(first, store.append_review_event(rid, event, op, ctx, expected_versions=expected,
                                                                  review=review))
                self.assertEqual(len(store.review_events(rid)), 1)
                self.assertEqual(store.get_current(rid)["review"]["revision"], expected["review_revision"] + 1)
                with self.assertRaises(storage.Conflict):
                    store.append_review_event(rid, {"other": 1}, op, ctx)
                with self.assertRaises(ValueError):
                    store.append_review_event(rid, ["not", "object"], str(uuid.uuid4()), ctx)
                with self.assertRaises(ValueError):
                    store.append_review_event(rid, {"x": "я" * storage.MAX_REVIEW_EVENT_BYTES}, str(uuid.uuid4()), ctx)
            finally:
                store.close()

    def test_new_format_apply_does_not_copy_table_into_review(self):
        """Новый формат: после событий и «Применить» в разборе нет списка событий, события — только в таблице."""
        with files() as (jp, md, version):
            review_pack.add_interaction_event(jp, "r1", version, "card_visible", SESSION)
            review_pack.add_answers(jp, db_record.answers_for(jp, [{"id": "r2", "version": version, "option": 0,
                                          "ts": "2026-11-25T10:00:00"}]), "local", trusted_actor="human")
            core_apply.apply_answers(jp, md)
            now = head(jp)
            self.assertNotIn("interaction_events", now["payload"])
            self.assertEqual([e["type"] for e in now["table"]], ["card_visible"])

    def test_page_answers_do_not_carry_events(self):
        """api/answers в SQLite: события карточек странице не отдаются (таблица без предела 2000)."""
        import review_page
        with files() as (jp, _md, version):
            review_pack.add_interaction_event(jp, "r1", version, "card_visible", SESSION)
            payload = review_page.answers_payload(jp)
            self.assertNotIn("interaction_events", payload)
            self.assertNotIn("interaction_events_dropped", payload)
            self.assertEqual(payload["pack_version"], version)
            self.assertIn("answer_states", payload)

    def test_page_omits_application_history_but_preserves_internal_state(self):
        import review_page
        with files() as (jp, md, version):
            review_pack.add_answers(jp, db_record.answers_for(jp, [{"id": "r2", "version": version, "option": 0,
                                          "ts": "2026-11-25T10:00:00"}]), "local", trusted_actor="human")
            core_apply.apply_answers(jp, md)
            before = review_pack.answers_state(jp)
            self.assertTrue(before["undo_snapshots"])
            self.assertTrue(before["application_events"])
            payload = review_page.answers_payload(jp)
            self.assertNotIn("undo_snapshots", payload)
            self.assertNotIn("application_events", payload)
            self.assertIn("answer_states", payload)
            after = review_pack.answers_state(jp)
            self.assertEqual(before["undo_snapshots"], after["undo_snapshots"])
            self.assertEqual(before["application_events"], after["application_events"])


class ValidateCopy(unittest.TestCase):
    def make(self, root, table=True):
        db = Path(root) / "state.sqlite3"
        storage.initialize(db, initial_display_name="Тест").close()
        if not table:
            conn = sqlite3.connect(db)
            conn.execute("DROP TABLE review_events")
            conn.commit()
            conn.close()
        return db

    def test_with_and_without_table(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(storage.validate_copy(self.make(root))["integrity"], "ok")
        with tempfile.TemporaryDirectory() as root:
            db = self.make(root, table=False)
            with self.assertRaises(storage.UnsupportedSchema):
                storage.validate_copy(db)
            with self.assertRaises(storage.UnsupportedSchema):
                storage.open_store(db)

    def test_bad_rows_and_columns_are_refused(self):
        with tempfile.TemporaryDirectory() as root:
            db = self.make(root)
            store = storage.open_store(db)
            try:
                identity = store.current_identity()
                ctx = store.capture_context(identity["installation_id"], "human")
                rid = str(uuid.uuid4())
                store.create_recording(rid, "x.wav", {"segments": []}, {"review": []}, str(uuid.uuid4()), ctx)
                store.append_review_event(rid, {"type": "card_visible"}, str(uuid.uuid4()), ctx)
            finally:
                store.close()
            self.assertEqual(storage.validate_copy(db)["integrity"], "ok")
            conn = sqlite3.connect(db)
            conn.execute("UPDATE review_events SET event_json='[1]'")
            conn.commit()
            conn.close()
            with self.assertRaisesRegex(storage.StorageError, "review event must be an object"):
                storage.validate_copy(db)
            conn = sqlite3.connect(db)
            conn.execute("UPDATE review_events SET event_json='{}', origin='page', operation_id=("
                         "SELECT operation_id FROM operations WHERE kind='create')")
            conn.commit()
            conn.close()
            with self.assertRaisesRegex(storage.StorageError, "operation mismatch"):
                storage.validate_copy(db)
        with tempfile.TemporaryDirectory() as root:
            db = self.make(root, table=False)
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE review_events (recording_id TEXT)")
            conn.commit()
            conn.close()
            with self.assertRaises(storage.UnsupportedSchema):
                storage.open_store(db)
            with self.assertRaises(storage.UnsupportedSchema):
                storage.validate_copy(db)


if __name__ == "__main__":
    unittest.main()
