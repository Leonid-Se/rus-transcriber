"""Блок Р, Р5: связь показа карточки с ответом (план Р, раздел 6, договор TR-8, SR-9).

Показ (card_visible) несёт участника и вкладку и отдаёт странице свой seq; ответ несёт show_seq, и сервер пишет связь,
только если показ той же карточки, места, версии, редакции, вкладки и того же участника. Участники — синтетические
«Тест-А», «Тест-Б»; все данные синтетические.
"""
import unittest
from pathlib import Path

import test_pause_buttons_short_answers as six     # первым: задаёт папку данных и путь к программе
from test_pause_buttons_short_answers import files

import db_record  # noqa: E402
import recordings  # noqa: E402
import review_answers  # noqa: E402
import review_pack  # noqa: E402
import storage  # noqa: E402

TAB, OTHER_TAB = "tab-aaaa-1111", "tab-bbbb-2222"
TOT = 1                     # вариант r4 «Заменить на «тот»»


class Base(six.Case):
    @staticmethod
    def people(jp, *names):
        return [review_pack.add_participant(jp, name)["user_id"] for name in names]

    @staticmethod
    def show(jp, version, aid, who, tab=TAB, kind="card_visible"):
        return review_pack.add_interaction_event(jp, aid, version, kind, tab, user_id=who)

    def answer(self, jp, version, aid, who, show_seq, tab=TAB, actor="human"):
        six.Case._ts += 1
        answer = {"id": aid, "version": version, "option": TOT, "session": tab,
                  "ts": f"2026-11-24T13:{six.Case._ts // 60:02d}:{six.Case._ts % 60:02d}"}
        if show_seq is not None:
            answer["show_seq"] = show_seq
        rep = review_pack.add_answers(jp, [db_record.answer_for(jp, answer)], "local", trusted_actor=actor,
                                      user_id=who)
        self.assertFalse(rep["rejected"], rep)
        return rep

    @staticmethod
    def events(jp):
        store, binding = recordings.open_for_document(jp)
        try:
            return store.review_events(binding["recording_id"])
        finally:
            store.close()

    @staticmethod
    def last_show_seq(jp, aid):
        store, binding = recordings.open_for_document(jp)
        try:
            rows = [r for r in store.review_answer_rows(binding["recording_id"]) if r["place_key"] == aid]
            return rows[-1]["show_seq"]
        finally:
            store.close()


class ShowEventTests(Base):
    def test_seq_for_new_and_repeated_show(self):
        """TR-8: api/event отдаёт seq и для нового показа, и для повтора (тогда — seq прежнего, без новой строки);
        другой участник или другая вкладка — новый показ."""
        with files() as (jp, md, version):
            a, b = self.people(jp, "Тест-А", "Тест-Б")
            first = self.show(jp, version, "r4", a)
            self.assertTrue(first["stored"])
            self.assertIsInstance(first["seq"], int)
            self.assertEqual((first["event"]["user_id"], first["event"]["session"]), (a, TAB))
            self.assertTrue(first["event"]["place_uid"])
            count = len(self.events(jp))
            self.assertEqual(self.show(jp, version, "r4", a), {"stored": False, "duplicate": True, "seq": first["seq"]})
            self.assertEqual(len(self.events(jp)), count)
            by_b = self.show(jp, version, "r4", b)
            other_tab = self.show(jp, version, "r4", a, tab=OTHER_TAB)
            self.assertTrue(by_b["stored"] and other_tab["stored"])
            self.assertEqual(len({first["seq"], by_b["seq"], other_tab["seq"]}), 3)

    def test_show_without_participant_is_not_a_repeat_of_new_one(self):
        """Вкладка до Р5 шлёт показ без участника: он пишется и сам с собой повторяется, но новый показ с участником
        его повтором не считается."""
        with files() as (jp, md, version):
            [a] = self.people(jp, "Тест-А")
            old = self.show(jp, version, "r4", None)
            self.assertTrue(old["stored"])
            self.assertNotIn("user_id", old["event"])
            self.assertEqual(self.show(jp, version, "r4", None)["seq"], old["seq"])
            new = self.show(jp, version, "r4", a)
            self.assertTrue(new["stored"])
            self.assertNotEqual(new["seq"], old["seq"])

    def test_unknown_participant_is_refused(self):
        with files() as (jp, md, version):
            count = len(self.events(jp))
            with self.assertRaises(storage.Refused):
                self.show(jp, version, "r4", "00000000-0000-4000-8000-000000000000")
            self.assertEqual(len(self.events(jp)), count)

    def test_other_events_carry_no_participant(self):
        """Участник — только у показа (решение Архитектора №7 по плану Р5)."""
        with files() as (jp, md, version):
            [a] = self.people(jp, "Тест-А")
            rep = self.show(jp, version, "r4", a, kind="audio_play")
            self.assertTrue(rep["stored"])
            self.assertNotIn("user_id", rep["event"])

    def test_show_does_not_reach_cloud(self):
        with files() as (jp, md, version):
            [b] = self.people(jp, "Тест-Б")
            self.show(jp, version, "r4", b)
            review_pack.cloud_bundle(jp)
            raw = (review_pack.pack_dir(jp) / "cloud" / "manifest.json").read_text(encoding="utf-8")
            self.assertNotIn(b, raw)


class ShowLinkTests(Base):
    def test_answer_after_own_show_is_linked(self):
        with files() as (jp, md, version):
            [a] = self.people(jp, "Тест-А")
            seq = self.show(jp, version, "r4", a)["seq"]
            self.answer(jp, version, "r4", a, seq)
            self.assertEqual(self.last_show_seq(jp, "r4"), seq)

    def test_mismatched_show_leaves_link_empty_and_answer_accepted(self):
        """Чужая вкладка, другой участник, другая карточка, не показ, показ без участника, неизвестный номер, номер не
        числом и ответ не человека — связи нет (NULL), ответ принят."""
        with files() as (jp, md, version):
            a, b = self.people(jp, "Тест-А", "Тест-Б")
            own = self.show(jp, version, "r4", a)["seq"]
            cases = {
                "другая вкладка": dict(who=a, show_seq=own, tab=OTHER_TAB),
                "другой участник": dict(who=b, show_seq=own),
                "другая карточка": dict(who=a, show_seq=self.show(jp, version, "r2", a)["seq"]),
                "не показ": dict(who=a, show_seq=self.show(jp, version, "r4", a, kind="audio_play")["seq"]),
                "показ без участника": dict(who=a, show_seq=self.show(jp, version, "r4", None)["seq"]),
                "неизвестный номер": dict(who=a, show_seq=10_000),
                "номер строкой": dict(who=a, show_seq=str(own)),
                "номер больше предела SQLite (T378-3)": dict(who=a, show_seq=2 ** 63),
                "ответ без человека (MCP, импорт)": dict(who=None, show_seq=own, actor="unknown"),
            }
            for name, case in cases.items():
                with self.subTest(name):
                    self.answer(jp, version, "r4", **case)
                    self.assertIsNone(self.last_show_seq(jp, "r4"))

    def test_link_checks_place_version_and_revision(self):
        """Место (place_uid), версия пакета и редакция карточки показа должны совпасть с ответом."""
        with files() as (jp, md, version):
            [a] = self.people(jp, "Тест-А")
            event = self.show(jp, version, "r4", a)["event"]
            item = next(it for it in review_pack.manifest(jp)["items"] if it["id"] == "r4")
            store, _ = recordings.open_for_document(jp)
            try:
                context = recordings.operation_context(store, "human", a)
            finally:
                store.close()
            answer = {"id": "r4", "version": version, "session": TAB, "show_seq": 7}
            self.assertEqual(review_answers.show_link(answer, item, {7: event}, context), 7)
            for name, changed in (("место", dict(event, place_uid="00000000-0000-4000-8000-000000000001")),
                                  ("версия", dict(event, version="other")), ("редакция", dict(event, rev=2))):
                with self.subTest(name):
                    self.assertIsNone(review_answers.show_link(answer, item, {7: changed}, context))


class PageTests(unittest.TestCase):
    def test_page_sends_participant_and_show_seq(self):
        """Страница: показ несёт участника, ответ — вкладку и номер показа этого участника; смена участника заново
        отдаёт карточки наблюдателю (новый показ)."""
        html = (Path(__file__).resolve().parents[1] / "cards.html").read_text(encoding="utf-8")
        for marker in ('if (type === "card_visible" && who) e.participant = who;',
                       "shownSeq.set(key, j.seq)",
                       "participant: who, session: pageSession};",
                       "if (show) body.show_seq = show;",
                       "cardObserver.unobserve(c); cardObserver.observe(c);"):
            with self.subTest(marker=marker):
                self.assertIn(marker, html)


if __name__ == "__main__":
    unittest.main()
