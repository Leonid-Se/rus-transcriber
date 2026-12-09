"""Блок Р, Р4: участники на странице карточек и явный выбор (план Р, раздел 3, А1, OR-2, приёмка 13, Н-№3).

Участники — синтетические «Тест-А», «Тест-Б», «Тест-В» в базе песочницы; пользователь установки — участник по
умолчанию. Все данные синтетические.
"""
import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

import test_pause_buttons_short_answers as six     # первым: задаёт папку данных и путь к программе
from test_pause_buttons_short_answers import files

import core_apply  # noqa: E402
import db_record  # noqa: E402
import recordings  # noqa: E402
import review_answers  # noqa: E402
import review_pack  # noqa: E402
import review_page  # noqa: E402
import storage  # noqa: E402

KEEP, TOT = 0, 1           # варианты r4: «Оставить как есть», «Заменить на «тот»»


class Base(six.Case):
    def answer(self, jp, version, aid, who, **row):
        """Ответ участника who со страницы ноутбука (как api/answer)."""
        six.Case._ts += 1
        answer = {"id": aid, "version": version, "ts": f"2026-11-24T12:{six.Case._ts // 60:02d}:{six.Case._ts % 60:02d}",
                  **row}
        return review_pack.add_answers(jp, [db_record.answer_for(jp, answer)], "local", trusted_actor="human",
                                       user_id=who)

    @staticmethod
    def rows(jp):
        store, binding = recordings.open_for_document(jp)
        try:
            rid = binding["recording_id"]
            return store.review_answer_rows(rid), store.review_decision_rows(rid)
        finally:
            store.close()

    @staticmethod
    def place(jp, aid):
        return next(p for p in review_pack.places_report(jp)["places"] if p["id"] == aid)

    @staticmethod
    def label(jp, aid):
        return review_pack.places_report(jp)["labels"][aid]

    @staticmethod
    def outcomes(rep):
        return {row["id"]: row for row in rep.get("outcomes") or []}

    @staticmethod
    def people(jp, *names):
        return [review_pack.add_participant(jp, name)["user_id"] for name in names]


class ParticipantTests(Base):
    def test_add_choose_answer_and_refusals(self):
        """Приёмка 13 (OR-2): Тест-Б добавлен, выбран, ответил — автор ответа он, на ноутбуке его имя. Повтор имени
        (другой регистр, лишние пробелы) и пустое имя — отказ с текстом для человека; участник не добавлен."""
        with files() as (jp, md, version):
            [b] = self.people(jp, "  Тест-Б ")
            names = review_pack.participants(jp)[0]
            self.assertEqual(names[b], "Тест-Б")
            for name, text in (("тест-б", "Участник Тест-Б уже есть — выберите его в списке"),
                               (" ТЕСТ-Б  ", "Участник Тест-Б уже есть — выберите его в списке"),
                               ("   ", storage.PARTICIPANT_EMPTY), (None, storage.PARTICIPANT_EMPTY)):
                with self.subTest(name=name), self.assertRaises(storage.Refused) as caught:
                    review_pack.add_participant(jp, name)
                self.assertEqual(str(caught.exception), text)
            self.assertEqual(len(review_pack.participants(jp)[0]), len(names))
            self.answer(jp, version, "r4", b, option=TOT)
            [row] = [r for r in self.rows(jp)[0] if r["place_key"] == "r4"]
            self.assertEqual((row["author_user_id"], row["author_kind"]), (b, "human"))
            self.assertEqual(self.place(jp, "r4")["answers"][0]["author"], "Тест-Б")

    def test_unknown_participant_is_refused_and_nothing_is_written(self):
        """Ответ и «Применить» от участника, которого нет в базе, — отказ; строк не прибавилось."""
        with files() as (jp, md, version):
            for who in (str(uuid.uuid4()), "не код"):
                with self.subTest(who=who), self.assertRaises(storage.Refused) as caught:
                    self.answer(jp, version, "r4", who, option=TOT)
                self.assertEqual(str(caught.exception), storage.PARTICIPANT_UNKNOWN)
            self.assertEqual(self.rows(jp), ([], []))
            self.answer(jp, version, "r4", None, option=TOT)
            with self.assertRaises(storage.Refused):
                core_apply.apply_answers(jp, md, user_id=str(uuid.uuid4()))
            self.assertEqual(self.rows(jp)[1], [])

    def test_restored_copy_refuses_new_participant(self):
        """Восстановленная копия базы (restore_guard) участника не добавляет — отказ русским текстом."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            storage.initialize(path, initial_display_name="Тест-А").close()
            db = sqlite3.connect(path, isolation_level=None)
            try:
                db.execute("UPDATE restore_guard SET locked=1 WHERE id=1")
            finally:
                db.close()
            store = storage.open_store(path)
            try:
                with self.assertRaises(storage.Refused) as caught:
                    store.add_participant("Тест-Б")
                self.assertEqual(str(caught.exception), storage.PARTICIPANT_RESTORED)
                self.assertEqual([u["display_name"] for u in store.list_users()], ["Тест-А"])
            finally:
                store.close()

    def test_participant_by_name_for_voice_review(self):
        """Голосовой разбор: участник по имени (без учёта регистра и пробелов); пусто — пользователь установки;
        неизвестное имя — отказ со списком имён."""
        with files() as (jp, md, version):
            [b] = self.people(jp, "Тест-Б")
            self.assertEqual(review_pack.participant_by_name(jp, "  тест-б "), b)
            self.assertIsNone(review_pack.participant_by_name(jp, ""))
            with self.assertRaises(storage.Refused) as caught:
                review_pack.participant_by_name(jp, "Тест-Я")
            self.assertIn("Тест-Б", str(caught.exception))
            self.assertTrue(str(caught.exception).startswith("Участник «Тест-Я» не найден"))


class ChoiceTests(Base):
    def test_two_laptop_participants_diverge(self):
        """Н-№3: Тест-А «как есть», Тест-Б «тот» на одном ноутбуке — расхождение, оба ответа сохранены и подписаны
        именами; «Применить» №4 не трогает."""
        with files() as (jp, md, version):
            a, b = self.people(jp, "Тест-А", "Тест-Б")
            self.answer(jp, version, "r4", a, option=KEEP)
            self.answer(jp, version, "r4", b, option=TOT)
            place = self.place(jp, "r4")
            self.assertEqual(place["state"], "diverged")
            self.assertEqual([x["author"] for x in place["answers"]], ["Тест-А", "Тест-Б"])
            rep = core_apply.apply_answers(jp, md, user_id=a)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "diverged")

    def test_explicit_choice_decides_ordinary_answer_does_not(self):
        """TR-1: обычный ответ Тест-А на спорное место его не решает; явный выбор Тест-А ответа Тест-Б (с меткой) —
        готово, «Применить» вносит «тот»; новый отличный ответ Тест-В снова даёт расхождение."""
        with files() as (jp, md, version):
            a, b, c = self.people(jp, "Тест-А", "Тест-Б", "Тест-В")
            self.answer(jp, version, "r4", a, option=KEEP)
            self.answer(jp, version, "r4", b, option=TOT)
            self.answer(jp, version, "r4", a, option=KEEP, note="уверен")
            self.assertEqual(self.place(jp, "r4")["state"], "diverged")
            got = self.answer(jp, version, "r4", a, option=TOT, seen_place_seq=self.label(jp, "r4"))
            self.assertTrue(got["accepted"][0].get("choice"), got)
            self.assertEqual(self.place(jp, "r4")["state"], "ready")
            rep = core_apply.apply_answers(jp, md, user_id=a)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            self.assertIn("тот", self.texts(jp))
            self.answer(jp, version, "r4", c, option=KEEP)
            self.assertEqual(self.place(jp, "r4")["state"], "diverged")

    def test_stale_choice_names_the_new_answer_author(self):
        """Выбор по устаревшей метке не записывается: «№N: пришёл новый ответ (Тест-В) — проверьте выбор»."""
        with files() as (jp, md, version):
            a, b, c = self.people(jp, "Тест-А", "Тест-Б", "Тест-В")
            self.answer(jp, version, "r4", a, option=KEEP)
            self.answer(jp, version, "r4", b, option=TOT)
            seen = self.label(jp, "r4")
            self.answer(jp, version, "r4", c, option=TOT)
            got = self.answer(jp, version, "r4", a, option=TOT, seen_place_seq=seen)
            n = self.place(jp, "r4")["card"]
            self.assertEqual(got["rejected"][0]["why"], f"№{n}: пришёл новый ответ (Тест-В) — проверьте выбор")
            self.assertFalse(any(r.get("chooses_answer_ids") for r in self.rows(jp)[0]))

    def test_decision_author_is_participant_who_applied(self):
        """Автор решения на странице — участник, нажавший «Применить»; «кто решал» — авторы ответов (OR-4)."""
        with files() as (jp, md, version):
            a, b = self.people(jp, "Тест-А", "Тест-Б")
            self.answer(jp, version, "r4", a, option=TOT)
            core_apply.apply_answers(jp, md, user_id=b)
            [applied] = [d for d in self.rows(jp)[1] if d["kind"] == "applied" and d["place_key"] == "r4"]
            self.assertEqual(applied["author"]["author_ref"]["user_id"], b)
            self.assertEqual(applied["author"]["author_ref"]["user_name_snapshot"], "Тест-Б")
            answer = next(r for r in self.rows(jp)[0] if r["answer_id"] == applied["outcome"]["answer_id"])
            self.assertEqual(answer["author_user_id"], a)

    def test_own_answer_changed_to_other_is_agreement(self):
        """T377-2 (опровергнута планом, SR-8): Тест-А сам сменил ответ на ответ Тест-Б — ответы совпали, место готово:
        это согласие двоих, а не решение за человека."""
        with files() as (jp, md, version):
            a, b = self.people(jp, "Тест-А", "Тест-Б")
            self.answer(jp, version, "r4", a, option=KEEP)
            self.answer(jp, version, "r4", b, option=TOT)
            self.answer(jp, version, "r4", a, option=TOT)
            self.assertEqual(self.place(jp, "r4")["state"], "ready")

    def test_apply_with_stale_label_names_the_new_answer_author(self):
        """O377-3: «Применить» по метке, после которой пришёл ответ, пропускает место и называет автора нового ответа."""
        with files() as (jp, md, version):
            a, c = self.people(jp, "Тест-А", "Тест-В")
            self.answer(jp, version, "r4", a, option=TOT)
            seen = review_pack.places_report(jp)["labels"]
            self.answer(jp, version, "r4", c, option=TOT)
            rep = core_apply.apply_answers(jp, md, seen=seen, user_id=a)
            row = self.outcomes(rep)["r4"]
            self.assertEqual((row["outcome"], row["why"]),
                             ("place_changed", "не применена: пришёл новый ответ (Тест-В) после просмотра — проверьте выбор"))

    def test_cloud_bundle_carries_no_people(self):
        """O377-1: ни имена, ни коды участников (и пользователя установки) не уходят в облачную выгрузку — ни в ответах
        готового места, ни в применённых ответах, ни в истории карточек, ни в исходах мест."""
        with files() as (jp, md, version):
            a, b = self.people(jp, "Тест-А", "Тест-Б")
            self.answer(jp, version, "r2", b, option=0)
            core_apply.apply_answers(jp, md, user_id=a)           # применённый ответ Тест-Б, решение Тест-А
            self.answer(jp, version, "r4", None, option=TOT)       # готовое место пользователя установки
            names, me = review_pack.participants(jp)
            review_pack.cloud_bundle(jp)
            raw = (review_pack.pack_dir(jp) / "cloud" / "manifest.json").read_text(encoding="utf-8")
            cloud = json.loads(raw)
            self.assertTrue(cloud["answers"] and cloud["applied_answers"], "проверка без ответов ничего не проверяет")
            for ident, name in names.items():
                with self.subTest(name=name):
                    self.assertNotIn(ident, raw)
                    self.assertNotIn(json.dumps(name, ensure_ascii=False), raw)
            for field in ("author_ref", "initiated_by", "user_name_snapshot", "author_user_id", "confirmed_by"):
                self.assertNotIn(f'"{field}"', raw)

    def test_names_stay_on_laptop(self):
        """Имена участников — только на ноутбуке (страница, MCP, rt); облачная выгрузка — без имён (решение
        Архитектора №7 по плану Р4)."""
        with files() as (jp, md, version):
            a, b = self.people(jp, "Тест-А", "Тест-Б")
            self.answer(jp, version, "r4", a, option=KEEP)
            self.answer(jp, version, "r4", b, option=TOT)
            payload = review_page.answers_payload(jp)
            self.assertEqual([x["author"] for x in payload["places"]["r4"]["answers"]], ["Тест-А", "Тест-Б"])
            self.assertIn({"user_id": b, "name": "Тест-Б"}, payload["participants"])
            self.assertEqual(payload["default_participant"], db_record.participant_of(jp))
            review_pack.cloud_bundle(jp)
            raw = (review_pack.pack_dir(jp) / "cloud" / "manifest.json").read_text(encoding="utf-8")
            self.assertNotIn("Тест-", raw)
            cloud = json.loads(raw)
            self.assertEqual({x["author"] for x in cloud["place_answers"]["r4"]["answers"]}, {"участник"})


if __name__ == "__main__":
    unittest.main()
