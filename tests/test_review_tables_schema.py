"""Блок Р, шаг Р1: таблицы workspaces, review_answers, review_decisions в схеме v5 — создание, _check_schema,
функции строк и проверки validate_copy на целых и испорченных копиях.

Только синтетика во временной папке: база — storage.initialize, запись — малый снимок, ответы — выдуманные.
"""
import atexit
import os
import shutil
import sqlite3
import sys
import hashlib
import tempfile
import unittest
import uuid
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="rt-review-tables-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:                       # данные программы — во временную папку до любого импорта
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import storage  # noqa: E402

TABLES = ("workspaces", "review_answers", "review_decisions")


def answer(place_key, place_uid, **extra):
    return {"place_key": place_key, "place_uid": place_uid, "pack_version": "20261209000000-abcdef", "card_rev": 1,
            "card_fp": "{}", "payload": {"kind": "option", "option": 1}, "source": "local", **extra}


def change(path, *statements):
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("PRAGMA ignore_check_constraints=ON")   # испорченная копия: обходит и CHECK схемы
        for sql, *args in statements:
            db.execute(sql, *args)
    finally:
        db.close()


class ReviewTables(unittest.TestCase):
    """Общая синтетическая база: запись, ответы на два места, решения (применено, попытка, возврат версии) и снимок
    разбора с итогом decisions/in_force."""

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="base-", dir=_TMP))
        cls.base = cls.dir / "state.sqlite3"
        store = storage.initialize(cls.base)
        try:
            user = store.create_user("Тест-А")
            installation = str(uuid.uuid4())
            store.bind_installation(installation, user)
            cls.ctx = ctx = store.capture_context(installation, "human")
            cls.rid = rid = str(uuid.uuid4())
            store.create_recording(rid, "synthetic/review", {"segments": [
                {"segment_id": "s1", "speaker": None, "words": [{"word_id": "w1", "w": "пример"}]}]},
                {"review": []}, str(uuid.uuid4()), ctx)
            cls.u1, cls.u2 = str(uuid.uuid4()), str(uuid.uuid4())
            first = store.submit_review_answers(rid, [answer("r1", cls.u1), answer("r2", cls.u2)],
                                                str(uuid.uuid4()), ctx)
            cls.a1, cls.a2 = first["answer_ids"]
            cls.op = str(uuid.uuid4())
            second = store.submit_review_answers(rid, [answer("r1", cls.u1, supersedes_answer_id=cls.a1)],
                                                 cls.op, ctx)
            cls.a3 = second["answer_ids"][0]
            with store._transaction():
                cls.applied = store._insert_review_decision(rid, {
                    "kind": "applied", "place_key": "r1", "place_uid": cls.u1, "answer_ids": [cls.a3],
                    "outcome": {"applied": True}}, cls.op)["decision_id"]
                cls.reverted = store._insert_review_decision(rid, {
                    "kind": "reverted", "place_key": "r2", "place_uid": cls.u2, "answer_ids": [cls.a2],
                    "outcome": {"outcome": "reverted"}}, cls.op)["decision_id"]
            store.commit_change(rid, {"source_revision": 1, "review_revision": 1}, str(uuid.uuid4()), ctx,
                                review={"review": [], "undo": {"review_pack": {
                                    "decisions": [cls.applied], "in_force": {"r1": cls.applied}}}})
            with store._transaction():
                cls.restored = store._insert_review_decision(rid, {
                    "kind": "restored", "answer_ids": [], "outcome": {}, "result_review_revision": 2,
                    "restored_from_revision": 1}, cls.op)["decision_id"]
        finally:
            store.close()
        for side in cls.dir.glob("state.sqlite3-*"):
            side.unlink()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def copy(self, *statements):
        target = Path(tempfile.mkdtemp(prefix="copy-", dir=_TMP)) / "state.sqlite3"
        self.addCleanup(shutil.rmtree, target.parent, ignore_errors=True)
        shutil.copyfile(self.base, target)
        if statements:
            change(target, *statements)
        return target

    def refused(self, message, *statements):
        with self.assertRaises(storage.StorageError) as caught:
            storage.validate_copy(self.copy(*statements))
        self.assertEqual(str(caught.exception), message)

    # создание и схема

    def test_new_base_has_tables_strict_and_one_workspace(self):
        db = sqlite3.connect(self.copy())
        try:
            for table in TABLES:
                sql = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
                self.assertTrue(sql.rstrip().endswith("STRICT"), table)
            self.assertEqual([row[0] for row in db.execute("SELECT name FROM workspaces")], ["Основное"])
        finally:
            db.close()
        self.assertEqual(storage.validate_copy(self.copy())["integrity"], "ok")

    def test_old_trial_base_gets_the_schema_parts_text(self):
        """Пробная база v5 без таблиц блока Р — отказ с текстом №363, база не меняется."""
        for table in TABLES:
            with self.subTest(table=table):
                path = self.copy((f"DROP TABLE {table}",))
                before = hashlib.sha256(path.read_bytes()).hexdigest()
                with self.assertRaises(storage.UnsupportedSchema) as caught:
                    storage.open_store(path).close()
                self.assertEqual(str(caught.exception), storage.SCHEMA_PARTS_MISSING)
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    def test_missing_column_is_refused_too(self):
        path = self.copy(("ALTER TABLE review_answers DROP COLUMN note",))
        with self.assertRaises(storage.UnsupportedSchema) as caught:
            storage.open_store(path).close()
        self.assertEqual(str(caught.exception), storage.SCHEMA_PARTS_MISSING)

    # функции строк

    def test_rows_share_one_seq_of_the_recording(self):
        store = storage.open_store(self.copy())
        try:
            answers = store.review_answer_rows(self.rid)
            decisions = store.review_decision_rows(self.rid)
        finally:
            store.close()
        self.assertEqual([row["seq"] for row in answers], [1, 2, 3])
        self.assertEqual([row["seq"] for row in decisions], [4, 5, 6])
        self.assertEqual(answers[2]["supersedes_answer_id"], self.a1)
        self.assertEqual((answers[0]["author_user_id"], answers[0]["author_kind"]),
                         (self.ctx["author_ref"]["user_id"], "human"))
        restored = decisions[2]
        self.assertEqual((restored["kind"], restored["place_key"], restored["place_uid"], restored["answer_ids"]),
                         ("restored", None, None, []))

    def test_submission_replay_conflict_and_all_or_nothing(self):
        store = storage.open_store(self.copy())
        try:
            op = str(uuid.uuid4())
            items = [answer("r1", self.u1, chooses_answer_ids=[self.a3])]
            result = store.submit_review_answers(self.rid, items, op, self.ctx)
            self.assertEqual(store.submit_review_answers(self.rid, items, op, self.ctx), result)
            with self.assertRaises(storage.Conflict):
                store.submit_review_answers(self.rid, [answer("r2", self.u2)], op, self.ctx)
            count = len(store.review_answer_rows(self.rid))
            with self.assertRaises(ValueError):           # два ответа на одно место в одной отправке
                store.submit_review_answers(self.rid, [answer("r3", self.u1), answer("r3", self.u1)],
                                            str(uuid.uuid4()), self.ctx)
            with self.assertRaises(ValueError):           # ссылка на ответ другого места посреди списка
                store.submit_review_answers(self.rid, [answer("r4", str(uuid.uuid4())),
                                                       answer("r1", self.u1, supersedes_answer_id=self.a2)],
                                            str(uuid.uuid4()), self.ctx)
            self.assertEqual(len(store.review_answer_rows(self.rid)), count)
        finally:
            store.close()

    def test_decision_needs_a_transaction_and_its_own_place(self):
        store = storage.open_store(self.copy())
        try:
            with self.assertRaises(storage.StorageError):
                store._insert_review_decision(self.rid, {"kind": "kept", "place_key": "r1", "place_uid": self.u1,
                                                         "answer_ids": [], "outcome": {}}, self.op)
            with self.assertRaises(ValueError), store._transaction():
                store._insert_review_decision(self.rid, {"kind": "applied", "place_key": "r1",
                                                         "place_uid": self.u1, "answer_ids": [self.a2],
                                                         "outcome": {}}, self.op)
            with self.assertRaises(ValueError), store._transaction():
                store._insert_review_decision(self.rid, {"kind": "restored", "place_key": "r1",
                                                         "place_uid": self.u1, "answer_ids": [], "outcome": {},
                                                         "result_review_revision": 2,
                                                         "restored_from_revision": 1}, self.op)
            with self.assertRaises(ValueError), store._transaction():      # без места — только restored
                store._insert_review_decision(self.rid, {"kind": "applied", "answer_ids": [], "outcome": {}},
                                              self.op)
        finally:
            store.close()

    # validate_copy: по испорченной копии на каждую проверку

    def test_damaged_copies_are_refused_by_name(self):
        cases = {
            "review seq collision": [("UPDATE review_decisions SET seq=1 WHERE decision_id=?", (self.applied,))],
            "review answer is malformed": [("UPDATE review_answers SET payload='[]' WHERE answer_id=?", (self.a1,))],
            "review answer author mismatch": [
                ("UPDATE review_answers SET author_kind='model' WHERE answer_id=?", (self.a1,))],
            "review answer reference mismatch": [
                ("UPDATE review_answers SET supersedes_answer_id=? WHERE answer_id=?", (self.a2, self.a3))],
            "review decision is malformed": [
                ("UPDATE review_decisions SET outcome='нет' WHERE decision_id=?", (self.applied,))],
            "restored decision mismatch": [
                ("UPDATE review_decisions SET restored_from_revision=NULL WHERE decision_id=?", (self.restored,))],
            "review decision reference mismatch": [
                ("UPDATE review_decisions SET answer_ids=? WHERE decision_id=?",
                 (f'["{self.a2}"]', self.applied))],
            "foreign key check failed": [
                ("UPDATE review_answers SET operation_id=? WHERE answer_id=?", (str(uuid.uuid4()), self.a1))],
        }
        for message, statements in cases.items():
            with self.subTest(message=message):
                self.refused(message, *statements)

    def test_only_restored_decision_is_without_place(self):
        self.refused("restored decision mismatch",
                     ("UPDATE review_decisions SET place_key=NULL, place_uid=NULL WHERE decision_id=?", (self.applied,)))
        db = sqlite3.connect(self.copy())                  # и CHECK схемы не даёт записать такую строку
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE review_decisions SET place_key=NULL, place_uid=NULL WHERE decision_id=?",
                           (self.applied,))
        finally:
            db.close()

    def test_base_without_workspace_is_refused(self):
        path = Path(tempfile.mkdtemp(prefix="empty-", dir=_TMP)) / "state.sqlite3"
        self.addCleanup(shutil.rmtree, path.parent, ignore_errors=True)
        storage.initialize(path).close()
        change(path, ("DELETE FROM workspaces",))
        with self.assertRaises(storage.StorageError) as caught:
            storage.validate_copy(path)
        self.assertEqual(str(caught.exception), "workspace missing")

    def test_reference_to_a_later_row_is_refused(self):
        self.refused("review answer reference mismatch",
                     ("UPDATE review_answers SET supersedes_answer_id=? WHERE answer_id=?", (self.a3, self.a1)))

    def test_withdraw_row_references_are_checked(self):
        """O373-7: строка снятия (возврат версии) ссылается только на прежние ответы своего места."""
        def withdraw(ids):
            return f'{{"kind": "{storage.WITHDRAW_KIND}", "answer_ids": {ids}}}'
        for ids, message in ((f'["{self.a1}"]', None),
                             (f'["{self.a2}"]', "review answer reference mismatch"),      # чужое место
                             (f'["{str(uuid.uuid4())}"]', "review answer reference mismatch"),  # нет такого
                             ("[]", "review answer is malformed")):
            with self.subTest(ids=ids):
                statement = ("UPDATE review_answers SET payload=? WHERE answer_id=?", (withdraw(ids), self.a3))
                if message is None:
                    storage.validate_copy(self.copy(statement))
                else:
                    self.refused(message, statement)

    def test_snapshot_summary_is_checked(self):
        """Итог снимка: решения той же записи, без restored; в силе — последнее решение места из списка."""
        def snapshot(pack):
            store = storage.open_store(path)
            try:
                store.commit_change(self.rid, {"source_revision": 1, "review_revision": 2}, str(uuid.uuid4()),
                                    self.ctx, review={"review": [], "undo": {"review_pack": pack}})
            finally:
                store.close()
            with self.assertRaises(storage.StorageError) as caught:
                storage.validate_copy(path)
            self.assertEqual(str(caught.exception), "review snapshot decisions mismatch")

        for pack in ({"decisions": [self.restored], "in_force": {}},
                     {"decisions": [str(uuid.uuid4())], "in_force": {}},
                     {"decisions": [self.applied], "in_force": {"r2": self.applied}},
                     {"decisions": [], "in_force": {"r1": self.applied}}):
            with self.subTest(pack=pack):
                path = self.copy()
                snapshot(pack)
        with self.subTest("decisions not in seq order"):
            path = self.copy()
            store = storage.open_store(path)
            try:
                with store._transaction():
                    kept = store._insert_review_decision(self.rid, {
                        "kind": "kept", "place_key": "r1", "place_uid": self.u1, "answer_ids": [self.a3],
                        "outcome": {}, "supersedes_decision_id": self.applied}, self.op)["decision_id"]
            finally:
                store.close()
            snapshot({"decisions": [kept, self.applied], "in_force": {"r1": self.applied}})


    # автоматический резерв (TR-7)

    def test_backup_summary_counts_answers_and_decisions(self):
        import autobackup

        def summary(path):
            db = sqlite3.connect(path)
            try:
                return autobackup.summary(db)
            finally:
                db.close()

        current = summary(self.copy())
        self.assertEqual([current["counts"][table] for table in TABLES], [1, 3, 3])
        old = dict(current, counts={k: v for k, v in current["counts"].items() if k not in TABLES})
        self.assertFalse(autobackup.suspicious(old, current))          # опись до блока Р и новая копия
        lost = summary(self.copy(("DELETE FROM review_answers WHERE answer_id=?", (self.a3,))))
        self.assertTrue(autobackup.suspicious(current, lost))           # пропала строка ответа


if __name__ == "__main__":
    unittest.main()
