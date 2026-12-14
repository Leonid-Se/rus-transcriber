"""Блок Р, Р2+Р3: ответы — строки review_answers, решения — строки review_decisions (приёмка плана Р, раздел 6).

Авторы ответов в этих тестах: человек установки (страница ноутбука, «local»), облачные страницы «pa» и «pb»
(ответы без автора, «cloud»). Все данные синтетические.
"""
import json
import unittest
import uuid

import test_pause_buttons_short_answers as six     # первым: задаёт папку данных и путь к программе
from test_pause_buttons_short_answers import files

import core_apply  # noqa: E402
import db_record  # noqa: E402
import recordings  # noqa: E402
import review_answers  # noqa: E402
import review_pack  # noqa: E402
import storage  # noqa: E402
import transcript  # noqa: E402

KEEP, TOT = 0, 1           # варианты r4: «Оставить как есть», «Заменить на «тот»»


class Base(six.Case):
    def local(self, jp, version, aid, **row):
        return self.save(jp, version, aid, **row)

    def cloud(self, jp, version, aid, page, **row):
        six.Case._ts += 1
        answer = db_record.answer_for(jp, {"id": aid, "version": version, "page_id": page,
                                           "ts": f"2026-11-24T11:00:{six.Case._ts % 60:02d}", **row})
        return review_pack.add_answers(jp, [answer], "cloud")

    @staticmethod
    def rows(jp):
        store, binding = recordings.open_for_document(jp)
        try:
            rid = binding["recording_id"]
            return store.review_answer_rows(rid), store.review_decision_rows(rid)
        finally:
            store.close()

    @staticmethod
    def places(jp):
        return review_pack.answers_state(jp)["places"]

    @staticmethod
    def revisions(jp):
        data = transcript.load(jp)
        return data.get("source_revision"), data.get("review_revision")


class DivergenceTests(Base):
    def test_cloud_and_laptop_diverge_then_laptop_choice_decides(self):
        """Приёмка 1: ответы ноутбука и облака расходятся — №4 пропущена с причиной, остальное применено; выбор на
        ноутбуке с меткой места решает её."""
        with files() as (jp, md, version):
            self.local(jp, version, "r2", option=0)
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            self.assertEqual(self.places(jp)["r4"]["state"], "diverged")
            rep = core_apply.apply_answers(jp, md)
            skipped = {row["id"]: row for row in rep.get("skipped_places") or []}
            self.assertEqual(skipped["r4"]["outcome"], "diverged")
            self.assertIn("ответы расходятся", skipped["r4"]["why"])
            self.assertEqual(self.outcomes(rep)["r2"]["outcome"], "applied")
            self.assertIn("та", self.texts(jp))
            label = review_pack.places_report(jp)["labels"]["r4"]
            got = self.local(jp, version, "r4", option=TOT, seen_place_seq=label)
            self.assertFalse(got["rejected"], got)
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            self.assertIn("тот", self.texts(jp))

    def test_stale_choice_is_not_written(self):
        """Приёмка 2 (б), 16: после показа пришёл ещё ответ — выбор с прежней меткой не записан, «проверьте выбор»."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            label = review_pack.places_report(jp)["labels"]["r4"]
            self.cloud(jp, version, "r4", "pa", option=TOT)
            before = len(self.rows(jp)[0])
            got = self.local(jp, version, "r4", option=TOT, seen_place_seq=label)
            self.assertIn("проверьте выбор", got["rejected"][0]["why"])
            self.assertEqual(len(self.rows(jp)[0]), before)

    def test_apply_without_changes_writes_nothing(self):
        """Приёмка 17 (SV-3): все карточки спорные — отчёт с номерами и причинами; ни ревизии, ни решений."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            before = self.revisions(jp)
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual([row["id"] for row in rep["skipped_places"]], ["r4"])
            self.assertEqual(self.revisions(jp), before)
            self.assertEqual(self.rows(jp)[1], [])


    def test_review_answers_text_numbers_variants_from_one(self):
        """rt review-answers: вариант 0 — «вариант 1», как на карточке (прежде номер 0 терялся как «нет значения»)."""
        import core
        with files() as (jp, _md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            rep = review_pack.places_report(jp)
            [row] = [r for r in rep["places"] if r["id"] == "r4"]
            text = core.review_answers_text(rep)
            self.assertIn(f"№{row['card']} — {row['state_ru']}", text)
            self.assertIn(f"вариант {KEEP + 1}", text)
            self.assertIn(f"вариант {TOT + 1}", text)


class SeenLabelsTests(Base):
    def test_place_with_changed_label_is_skipped_others_applied(self):
        """Приёмка 2 (в, г): вход передал метки — место, где после чтения пришёл ответ, не применяется."""
        with files() as (jp, md, version):
            self.local(jp, version, "r2", option=0)
            self.local(jp, version, "r4", option=TOT)
            seen = review_pack.places_report(jp)["labels"]
            self.local(jp, version, "r4", option=TOT)          # тот же автор, тот же ответ — метка новая
            rep = core_apply.apply_answers(jp, md, actor="model", seen=seen)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "place_changed")
            self.assertEqual(self.outcomes(rep)["r2"]["outcome"], "applied")
            self.assertNotIn("тот", self.texts(jp))
            rep = core_apply.apply_answers(jp, md, actor="model")
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")

    def test_three_conflicts_in_a_row_leave_transcript_unchanged(self):
        """Приёмка 2 (а-2): метки меняются во время каждой сборки — три отказа, сообщение, стенограмма та же."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=TOT)
            before = transcript.load(jp)
            real = core_apply._apply_once
            calls = []

            def racing(*a, **kw):
                calls.append(1)
                raise storage.Conflict(core_apply.LABELS_CHANGED)

            core_apply._apply_once = racing
            try:
                with self.assertRaisesRegex(core_apply.CoreError, "Применить"):
                    core_apply.apply_answers(jp, md)
            finally:
                core_apply._apply_once = real
            self.assertEqual(len(calls), core_apply.APPLY_RETRIES)
            self.assertEqual(transcript.load(jp), before)


class SubmissionTests(Base):
    def test_repeat_returns_previous_result_and_other_data_is_refused(self):
        """Приёмка 3 (2.3): повтор той же отправки — прежний результат без новых строк; тот же ключ с другими
        данными — отказ."""
        with files() as (jp, md, version):
            answer = db_record.answer_for(jp, {"id": "r4", "version": version, "option": TOT,
                                               "ts": "2026-11-24T12:00:00"})
            key = str(uuid.uuid4())
            first = review_pack.add_answers(jp, [answer], "local", trusted_actor="human", submission_id=key)
            count = len(self.rows(jp)[0])
            again = review_pack.add_answers(jp, [answer], "local", trusted_actor="human", submission_id=key)
            self.assertEqual(again["accepted"], first["accepted"])
            self.assertEqual(len(self.rows(jp)[0]), count)
            with self.assertRaises(Exception):
                review_pack.add_answers(jp, [dict(answer, option=KEEP)], "local", trusted_actor="human",
                                        submission_id=key)

    def test_same_cloud_answer_uid_is_not_stored_twice(self):
        """Приёмка 3 (SV-7): повторная выгрузка того же облачного ответа — без дубля."""
        with files() as (jp, md, version):
            self.cloud(jp, version, "r4", "pa", option=TOT, cloud_answer_uid="u1")
            count = len(self.rows(jp)[0])
            got = self.cloud(jp, version, "r4", "pa", option=TOT, cloud_answer_uid="u1")
            self.assertEqual(got["accepted"][0].get("note"), "уже загружен")
            self.assertEqual(len(self.rows(jp)[0]), count)

    def test_answer_to_recreated_place_is_refused(self):
        """Приёмка 15 (SV-1): код места ответа не совпал — ответ не записан, «№N изменилась — ответьте заново»."""
        with files() as (jp, md, version):
            answer = {"id": "r4", "version": version, "option": TOT, "place_uid": str(uuid.uuid4())}
            got = review_pack.add_answers(jp, [answer], "cloud")
            self.assertIn("ответьте заново", got["rejected"][0]["why"])
            self.assertEqual(self.rows(jp)[0], [])

    def test_answer_without_place_code_is_refused(self):
        """2.0: ответ без кода места (страница до блока Р) не принимается."""
        with files() as (jp, md, version):
            with self.assertRaisesRegex(ValueError, "до блока Р"):
                review_pack.add_answers(jp, [{"id": "r4", "version": version, "option": TOT}], "local",
                                        trusted_actor="human")


class ConfirmationAndDecisionTests(Base):
    def test_unconfirmed_cloud_answer_waits_alone(self):
        """Приёмка 9: облачный ответ без подтверждения — ждёт только его карточка, остальные применяются."""
        with files() as (jp, md, version):
            self.local(jp, version, "r2", option=0)
            self.cloud(jp, version, "r4", "pa", option=TOT)
            self.assertEqual(self.places(jp)["r4"]["state"], "waiting")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "waiting_confirmation")
            self.assertEqual(self.outcomes(rep)["r2"]["outcome"], "applied")

    def test_two_cloud_pages_diverge(self):
        """Приёмка 9: два облачных расходящихся ответа — расхождение."""
        with files() as (jp, md, version):
            self.cloud(jp, version, "r4", "pa", option=TOT)
            self.cloud(jp, version, "r4", "pb", option=KEEP)
            self.assertEqual(self.places(jp)["r4"]["state"], "diverged")

    def test_same_page_answer_replaces_its_previous(self):
        """Приёмка 3 (OR-9): две выгрузки одной облачной страницы — замена, не расхождение."""
        with files() as (jp, md, version):
            self.cloud(jp, version, "r4", "pa", option=KEEP)
            self.cloud(jp, version, "r4", "pa", option=TOT)
            place = self.places(jp)["r4"]
            self.assertEqual(place["state"], "waiting")
            self.assertEqual(len(place["answers"]), 1)

    def test_matching_answers_give_one_decision_with_both(self):
        """Приёмка 8, 10, 18: совпавшие ответы двоих — одно решение со списком из двух; MCP — действие агента;
        документ ссылается на decision_id строки таблицы."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=TOT)
            self.cloud(jp, version, "r4", "pa", option=TOT)
            store, binding = recordings.open_for_document(jp)
            try:
                rid = binding["recording_id"]
                state = review_answers.pack_state(store, rid)
            finally:
                store.close()
            cloud_row = next(r for r in state["_answer_rows"] if r["source"] == "cloud")
            import core_conflicts
            snapshot = core_conflicts.prepare_answer_confirmation(rid, [cloud_row["answer_id"]])
            core_conflicts.confirm_review_answers(snapshot)
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            rep = core_apply.apply_answers(jp, md, actor="model")
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            answers, decisions = self.rows(jp)
            applied = [d for d in decisions if d["kind"] == "applied"]
            self.assertEqual(len(applied), 1)
            self.assertEqual(len(applied[0]["answer_ids"]), 2)
            self.assertIn(cloud_row["answer_id"], applied[0]["outcome"]["confirmed_by"])
            self.assertEqual(applied[0]["author"]["actor_kind"], "model")
            review = json.loads(jp.read_text(encoding="utf-8"))["review"]
            ids = [row.get("decision_id") for row in review.get("applications") or []]
            self.assertIn(applied[0]["decision_id"], ids)

    def test_confirmed_cloud_answer_applies_and_next_answer_of_page_waits_again(self):
        """Приёмка 12 (SV-4): подтверждённый облачный ответ применяется, confirmed_by — подтвердивший, второго
        голоса нет; следующий ответ той же облачной страницы снова ждёт подтверждения."""
        with files() as (jp, md, version):
            self.cloud(jp, version, "r4", "pa", option=TOT)
            confirmed = db_record.confirm_answer(jp, "r4")
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            [applied] = [d for d in self.rows(jp)[1] if d["kind"] == "applied"]
            self.assertEqual(applied["answer_ids"], [confirmed])
            self.assertEqual(list(applied["outcome"]["confirmed_by"]), [confirmed])
            self.cloud(jp, version, "r4", "pa", option=KEEP)
            self.assertEqual(self.places(jp)["r4"]["state"], "waiting")


    def test_two_unconfirmed_on_one_place_in_one_call_are_refused(self):
        """Приёмка 12 (OR-7): два ответа без автора на одно место одним вызовом по номеру места — отказ."""
        with files() as (jp, md, version):
            self.cloud(jp, version, "r4", "pa", option=TOT)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            store, binding = recordings.open_for_document(jp)
            rid = binding["recording_id"]
            store.close()
            import core_conflicts
            with self.assertRaises(Exception):
                core_conflicts.prepare_answer_confirmation(rid, ["r4"])



class AfterDecisionTests(Base):
    """Приёмка 14 (OR-4): ответ после выбора и после «Применить»; решавшие — авторы ответов решения."""

    def choose(self, jp, version, aid, option, key=None):
        label = review_pack.places_report(jp)["labels"][aid]
        answer = db_record.answer_for(jp, {"id": aid, "version": version, "option": option,
                                           "seen_place_seq": label, "ts": "2026-11-24T12:30:00"})
        return review_pack.add_answers(jp, [answer], "local", trusted_actor="human",
                                       submission_id=key or str(uuid.uuid4()))

    def test_answer_after_choice(self):
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            self.assertFalse(self.choose(jp, version, "r4", TOT)["rejected"])
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            self.local(jp, version, "r4", option=KEEP)       # сделавший выбор передумал: расхождения с собой нет
            place = self.places(jp)["r4"]
            self.assertEqual((place["state"], place["effective"]["payload"]["option"]), ("ready", KEEP))
            self.cloud(jp, version, "r4", "pa", option=TOT)  # другой автор после выбора ответил иначе
            self.assertEqual(self.places(jp)["r4"]["state"], "diverged")

    def test_answer_after_apply_by_someone_else(self):
        """«Применить» нажал агент (MCP), решал человек: новый отличный ответ облака — расхождение; новый ответ
        самого решавшего — нет, он заменяет применённый."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=TOT)
            rep = core_apply.apply_answers(jp, md, actor="model")
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            self.local(jp, version, "r4", option=KEEP)
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            rep = core_apply.apply_answers(jp, md)           # новый ответ решавшего заменяет применённый
            self.assertEqual(self.outcomes(rep)["r4"].get("detail"), "прежний ответ заменён")
            self.assertNotIn("тот", self.texts(jp))
            self.cloud(jp, version, "r4", "pa", option=TOT)
            self.assertEqual(self.places(jp)["r4"]["state"], "diverged")

    def test_two_tabs_choose_by_one_label(self):
        """Приёмка 16 (SV-2): две вкладки выбирают по одной метке — записан один выбор, второй — «проверьте
        выбор»; повтор первого выбора с тем же ключом — прежний результат без новых строк."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            label = review_pack.places_report(jp)["labels"]["r4"]
            key = str(uuid.uuid4())
            answer = lambda option: db_record.answer_for(jp, {"id": "r4", "version": version, "option": option,
                                                              "seen_place_seq": label, "ts": "2026-11-24T12:40:00"})
            first = review_pack.add_answers(jp, [answer(TOT)], "local", trusted_actor="human", submission_id=key)
            self.assertFalse(first["rejected"], first)
            count = len(self.rows(jp)[0])
            second = review_pack.add_answers(jp, [answer(KEEP)], "local", trusted_actor="human",
                                             submission_id=str(uuid.uuid4()))
            self.assertIn("проверьте выбор", second["rejected"][0]["why"])
            again = review_pack.add_answers(jp, [answer(TOT)], "local", trusted_actor="human", submission_id=key)
            self.assertEqual(again["accepted"], first["accepted"])
            self.assertEqual(len(self.rows(jp)[0]), count)
            self.assertEqual(self.places(jp)["r4"]["effective"]["payload"]["option"], TOT)

    def test_answer_of_old_place_code_does_not_count_for_new_place(self):
        """Приёмка 5 (TR-3): место с тем же rN и теми же полями, но новым кодом — прежний ответ к нему не относится."""
        rows = [{"answer_id": "a1", "place_key": "r4", "place_uid": "old", "card_rev": 1, "pack_version": "v",
                 "seq": 1, "state": "submitted", "source": "local", "author_kind": "human", "author_user_id": "u",
                 "payload": {"kind": "option", "option": TOT}}]
        item = {"id": "r4", "place_uid": "new", "rev": 1}
        place = review_answers.place_answers(rows, item, version="v")
        self.assertEqual((place["state"], place["place_seq"]), ("none", 0))
        self.assertEqual(review_answers.place_answers(rows, dict(item, place_uid="old"), version="v")["state"], "ready")


class ChoiceRightsTests(Base):
    """Проверка Terra PR №373: выбор при расхождении делает только человек на странице ноутбука (раздел 3, А10);
    «пропуск» выбором не бывает (SR-8); страница не показывает прежний ответ вместо расхождения."""

    def label(self, jp):
        return review_pack.places_report(jp)["labels"]["r4"]

    def choices(self, jp):
        return [r for r in self.rows(jp)[0] if r.get("chooses_answer_ids")]

    def test_import_with_label_does_not_decide_divergence(self):
        """T373-2, сценарий 3: импорт (облако, MCP с source «local») с актуальной меткой — обычный ответ, спор
        остаётся; выбор человека с устаревшей меткой отклонён, с актуальной — записан один раз и решает место."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            old = self.label(jp)
            got = self.cloud(jp, version, "r4", "pa", option=TOT, seen_place_seq=old)
            self.assertEqual([c["id"] for c in got["conflicts"]], ["r4"])
            self.assertNotIn("choice", got["accepted"][0])
            mcp = db_record.answer_for(jp, {"id": "r4", "version": version, "option": TOT,
                                            "seen_place_seq": self.label(jp), "ts": "2026-11-24T12:50:00"})
            got = review_pack.add_answers(jp, [mcp], "local")                 # import_answers(source="local")
            self.assertEqual([c["id"] for c in got["conflicts"]], ["r4"])
            self.assertEqual(self.choices(jp), [])
            self.assertEqual(self.places(jp)["r4"]["state"], "diverged")
            stale = self.local(jp, version, "r4", option=TOT, seen_place_seq=old)
            self.assertIn("проверьте выбор", stale["rejected"][0]["why"])
            key = str(uuid.uuid4())
            human = db_record.answer_for(jp, {"id": "r4", "version": version, "option": TOT,
                                              "seen_place_seq": self.label(jp), "ts": "2026-11-24T12:55:00"})
            first = review_pack.add_answers(jp, [human], "local", trusted_actor="human", submission_id=key)
            self.assertTrue(first["accepted"][0].get("choice"), first)
            again = review_pack.add_answers(jp, [human], "local", trusted_actor="human", submission_id=key)
            self.assertEqual(again["accepted"], first["accepted"])
            self.assertEqual(len(self.choices(jp)), 1)
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")

    def test_store_refuses_choice_without_human(self):
        """T373-2 по корню: строку выбора не записать от имени не человека, какой бы вход её ни собрал."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            row = self.rows(jp)[0][-1]
            request = [{**{k: row[k] for k in ("place_key", "place_uid", "pack_version", "card_rev", "card_fp")},
                        "source": "import", "payload": {"kind": "option", "option": TOT},
                        "chooses_answer_ids": [r["answer_id"] for r in self.rows(jp)[0]]}]
            with recordings.operation_for_document(jp, "unknown"):
                context = recordings.context_for_document(jp)
                store, binding = recordings.open_for_document(jp)
                try:
                    with self.assertRaisesRegex(ValueError, "only a human answer can choose"):
                        store.submit_review_answers(binding["recording_id"], request, str(uuid.uuid4()), context)
                finally:
                    store.close()
            self.assertEqual(self.choices(jp), [])

    def test_skip_on_diverged_card_is_not_a_choice(self):
        """T373-3, сценарий 2: «Пропустить» на спорной карточке (страница шлёт метку) — не выбор: спор двух других
        авторов остаётся, «Применить» пропускает №4, стенограмма и решения не меняются."""
        with files() as (jp, md, version):
            self.cloud(jp, version, "r4", "pa", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            texts = self.texts(jp)
            got = self.local(jp, version, "r4", kind="skip", text="пропущено", seen_place_seq=self.label(jp))
            self.assertFalse(got["rejected"], got)
            self.assertEqual(self.choices(jp), [])
            self.assertEqual(self.places(jp)["r4"]["state"], "diverged")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual([row["id"] for row in rep["skipped_places"]], ["r4"])
            self.assertEqual(self.texts(jp), texts)
            self.assertEqual(self.rows(jp)[1], [])

    def test_skip_withdraws_own_answer_but_does_not_apply_the_other(self):
        """T373-3: пропуск снимает только прежний ответ самого пропустившего (SR-8); ответ облака без автора после
        этого ждёт подтверждения человеком и не применяется."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.cloud(jp, version, "r4", "pb", option=TOT)
            texts = self.texts(jp)
            self.local(jp, version, "r4", kind="skip", text="пропущено", seen_place_seq=self.label(jp))
            self.assertEqual(self.choices(jp), [])
            self.assertEqual(self.places(jp)["r4"]["state"], "waiting")
            rep = core_apply.apply_answers(jp, md)
            self.assertNotEqual(self.outcomes(rep).get("r4", {}).get("outcome"), "applied")
            self.assertEqual(self.texts(jp), texts)

    def test_page_gets_no_stale_answer_for_diverged_place(self):
        """T373-4, сценарий 4: на ноутбуке manifest.json страницы ответов не несёт (их даёт только api/answers, где у
        спорного места действующего ответа нет); в облачной выгрузке ответы и исходы мест — из одного чтения."""
        import review_page
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            self.assertIn("r4", review_page.answers_payload(jp)["answers"])
            self.cloud(jp, version, "r4", "pb", option=TOT)
            self.assertNotIn("answers", review_page.page_manifest(jp))
            payload = review_page.answers_payload(jp)
            self.assertNotIn("r4", payload["answers"])
            self.assertEqual(payload["places"]["r4"]["state"], "diverged")
            self.assertEqual(len(payload["places"]["r4"]["answers"]), 2)
            review_pack.cloud_bundle(jp)
            pd = review_pack.pack_dir(jp)
            cloud = json.loads((pd / "cloud" / "manifest.json").read_text(encoding="utf-8"))
            self.assertNotIn("r4", cloud["answers"])
            self.assertEqual(cloud["place_answers"]["r4"]["state"], "diverged")


class RestoreAndLaptopAnswerTests(Base):
    """Проверка Opus PR №373: возврат версии снимает ответы, пришедшие после возвращённой ревизии (O373-1); ответ
    человека на ноутбуке по месту с чужим ответом — выбор, совпавший с ожидающим — подтверждение (O373-2)."""

    @staticmethod
    def restore(jp, source, review):
        import core
        store, binding = recordings.open_for_document(jp)
        store.close()
        snapshot = core.prepare_restore_snapshot(binding["recording_id"], source, review)
        return core.restore_recording_revision(snapshot)

    @staticmethod
    def _backdate_answer(jp, answer_id):
        """created_at ответа — раньше операции возвращаемой ревизии (часы другой машины)."""
        store, binding = recordings.open_for_document(jp)
        try:
            store.db.execute("UPDATE review_answers SET created_at='2000-01-01T00:00:00+00:00' WHERE answer_id=?",
                             (answer_id,))
            store.db.commit()
        finally:
            store.close()

    @staticmethod
    def _withdraw_ids(rows):
        return {ident for r in rows if r["payload"].get("kind") == storage.WITHDRAW_KIND
                for ident in r["payload"]["answer_ids"]}

    def test_restore_is_not_undone_by_next_apply(self):
        """O373-1: «как есть» применено, затем «тот» заменил его; возврат версии до замены снимает «тот» строкой
        снятия; «Применить» другой карточки №4 не меняет; ответ после возврата учитывается как обычно."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=KEEP)
            core_apply.apply_answers(jp, md)
            source, review = self.revisions(jp)
            self.local(jp, version, "r4", option=TOT)
            core_apply.apply_answers(jp, md)
            self.assertIn("тот", self.texts(jp))
            self.restore(jp, source, review)
            self.assertNotIn("тот", self.texts(jp))
            [withdraw] = [r for r in self.rows(jp)[0] if r["payload"].get("kind") == storage.WITHDRAW_KIND]
            self.assertEqual((withdraw["place_key"], withdraw["payload"]["reason"]), ("r4", "возврат версии"))
            place = self.places(jp)["r4"]
            self.assertNotEqual((place.get("effective") or {}).get("payload", {}).get("option"), TOT, place)
            r4_decisions = lambda: [d["decision_id"] for d in self.rows(jp)[1] if d["place_key"] == "r4"]
            before = r4_decisions()
            self.local(jp, version, "r2", option=0)
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r2"]["outcome"], "applied")
            self.assertEqual(r4_decisions(), before)            # №4 не тронута: нового решения нет
            self.assertNotIn("тот", self.texts(jp))
            self.local(jp, version, "r4", option=TOT)            # ответ после возврата — как обычно
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            self.assertIn("тот", self.texts(jp))

    def test_restore_withdraws_answer_given_before_and_applied_after(self):
        """O373-6: человек ответил на №4 «тот», затем правка текста создала ревизию, затем «Применить» внесло «тот».
        Возврат к ревизии правки убирает «тот» и снимает ответ строкой снятия; следующее «Применить» его не вносит."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=TOT)
            transcript.edit_span(jp, md, 0.4, 1.1, "старт", by="human")
            source, review = self.revisions(jp)
            core_apply.apply_answers(jp, md)
            self.assertIn("тот", self.texts(jp))
            self.restore(jp, source, review)
            self.assertNotIn("тот", self.texts(jp))
            withdrawn = [r for r in self.rows(jp)[0] if r["payload"].get("kind") == storage.WITHDRAW_KIND]
            self.assertEqual([r["place_key"] for r in withdrawn], ["r4"])
            self.assertEqual(self.places(jp)["r4"]["state"], "none")
            self.local(jp, version, "r2", option=0)
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r2"]["outcome"], "applied")
            self.assertNotIn("r4", self.outcomes(rep))
            self.assertNotIn("тот", self.texts(jp))

    def test_restore_keeps_answer_in_force_there(self):
        """O373-6: ответ, внесённый в возвращаемой ревизии, остаётся внесённым и не снимается; снимается только
        поздний ответ, который его заменил."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=TOT)
            core_apply.apply_answers(jp, md)
            source, review = self.revisions(jp)
            first = next(r["answer_id"] for r in self.rows(jp)[0] if r["place_key"] == "r4")
            self.local(jp, version, "r4", option=KEEP)
            core_apply.apply_answers(jp, md)
            self.assertNotIn("тот", self.texts(jp))
            self.restore(jp, source, review)
            self.assertIn("тот", self.texts(jp))
            [withdraw] = [r for r in self.rows(jp)[0] if r["payload"].get("kind") == storage.WITHDRAW_KIND]
            self.assertNotIn(first, withdraw["payload"]["answer_ids"])
            place = self.places(jp)["r4"]
            self.assertEqual((place["state"], place["effective"]["answer_id"]), ("ready", first))
            self.local(jp, version, "r2", option=0)
            core_apply.apply_answers(jp, md)
            self.assertIn("тот", self.texts(jp))

    def test_restore_withdraws_late_answer_with_earlier_clock(self):
        """Шаг B: ответ записан после возвращаемой ревизии, но created_at у него меньше (обратные часы), решения
        на него нет; возврат снимает его по порядку операций, и следующее «Применить» его не вносит."""
        with files() as (jp, md, version):
            self.local(jp, version, "r2", option=0)
            core_apply.apply_answers(jp, md)
            source, review = self.revisions(jp)
            self.local(jp, version, "r4", option=TOT)
            late = next(r["answer_id"] for r in self.rows(jp)[0]
                        if r["place_key"] == "r4" and r["state"] == "submitted")
            self._backdate_answer(jp, late)
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            self.restore(jp, source, review)
            self.assertIn(late, self._withdraw_ids(self.rows(jp)[0]))
            self.assertEqual(self.places(jp)["r4"]["state"], "none")
            core_apply.apply_answers(jp, md)
            self.assertNotIn("тот", self.texts(jp))

    def test_restore_withdraw_after_backup_restore_keeps_operation_order(self):
        """Шаг B: тот же сценарий после backup -> restore_from_backup в новый destination: порядок
        operations.rowid в копии прежний, возврат на восстановленной базе снимает поздний ответ."""
        import core_conflicts
        with files() as (jp, md, version):
            self.local(jp, version, "r2", option=0)
            core_apply.apply_answers(jp, md)
            source, review = self.revisions(jp)
            self.local(jp, version, "r4", option=TOT)
            late = next(r["answer_id"] for r in self.rows(jp)[0]
                        if r["place_key"] == "r4" and r["state"] == "submitted")
            self._backdate_answer(jp, late)
            store, binding = recordings.open_for_document(jp)
            rid = binding["recording_id"]
            user_id = store.current_identity()["user_id"]
            before = {op: rowid for rowid, op in store.db.execute("SELECT rowid, operation_id FROM operations")}
            backup_path = jp.parent / "backup.sqlite3"
            store.backup(backup_path)
            store.close()
            mapping = {}
            for number, root in enumerate(core_conflicts.inspect_backup(backup_path)["roots"]):
                if root["kind"] == "audio":
                    mapping[root["root_id"]] = root["path"]          # место аудио — та же папка, где оно лежит
                    continue
                target = jp.parent.parent / f"restored-root-{number}"
                target.mkdir()
                mapping[root["root_id"]] = target
            restored_db = jp.parent / "restored.sqlite3"
            core_conflicts.restore_from_backup(backup_path, restored_db, mapping, user_id, replace=False)
            restored = storage.open_store(restored_db)
            try:
                after = {op: rowid for rowid, op in restored.db.execute(
                    "SELECT rowid, operation_id FROM operations")}
                self.assertEqual(before, after)
                root_id = restored.db.execute(
                    "SELECT root_id FROM document_outbox WHERE recording_id=? "
                    "ORDER BY document_revision DESC LIMIT 1", (rid,)).fetchone()[0]
                expected = dict(restored.db.execute(
                    "SELECT source_revision, review_revision FROM recordings WHERE recording_id=?",
                    (rid,)).fetchone())
                restored.restore_with_document(rid, source, review, expected, str(uuid.uuid4()),
                                               recordings.operation_context(restored, "human"),
                                               root_id=root_id, generated_at="restore-after-backup")
                self.assertIn(late, self._withdraw_ids(restored.review_answer_rows(rid)))
            finally:
                restored.close()
            self.assertEqual(storage.validate_copy(restored_db)["integrity"], "ok")

    def test_restore_chain_back_to_applied_revision_makes_place_ready(self):
        """Шаг B: цепочка возвратов R0 -> R1 -> R0 -> R1: место снова «готово» с прежним внесённым ответом
        (снятый промежуточным возвратом ответ решения в силе не считается снятым), новый ответ его заменяет
        со ссылкой supersedes на него."""
        with files() as (jp, md, version):
            source0, review0 = self.revisions(jp)
            self.local(jp, version, "r4", option=TOT)
            core_apply.apply_answers(jp, md)
            source1, review1 = self.revisions(jp)
            first = next(r["answer_id"] for r in self.rows(jp)[0]
                         if r["place_key"] == "r4" and r["state"] == "submitted")
            self.restore(jp, source0, review0)
            self.assertNotIn("тот", self.texts(jp))
            self.assertIn(first, self._withdraw_ids(self.rows(jp)[0]))
            self.restore(jp, source1, review1)
            self.assertIn("тот", self.texts(jp))
            place = self.places(jp)["r4"]
            self.assertEqual((place["state"], place["effective"]["answer_id"]), ("ready", first))
            self.local(jp, version, "r4", option=KEEP)
            new = max((r for r in self.rows(jp)[0] if r["place_key"] == "r4" and r["state"] == "submitted"
                       and r["payload"].get("option") == KEEP), key=lambda r: r["seq"])
            self.assertEqual(new["supersedes_answer_id"], first)
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            self.assertNotIn("тот", self.texts(jp))

    def test_restore_chain_then_skip_keeps_in_force_answer(self):
        """Шаг B, замечание приёмки PR №385: после цепочки R0 -> R1 -> R0 -> R1 пропуск того же автора поверх снова
        действующего внесённого ответа его не меняет и не теряет: пропуск не записывается строкой, место остаётся
        «готово» с ответом решения в силе, документ прежний."""
        with files() as (jp, md, version):
            source0, review0 = self.revisions(jp)
            self.local(jp, version, "r4", option=TOT)
            core_apply.apply_answers(jp, md)
            source1, review1 = self.revisions(jp)
            first = next(r["answer_id"] for r in self.rows(jp)[0]
                         if r["place_key"] == "r4" and r["state"] == "submitted")
            self.restore(jp, source0, review0)
            self.assertIn(first, self._withdraw_ids(self.rows(jp)[0]))
            self.restore(jp, source1, review1)
            place = self.places(jp)["r4"]
            self.assertEqual((place["state"], place["effective"]["answer_id"]), ("ready", first))
            decisions_before = [d["decision_id"] for d in self.rows(jp)[1] if d["place_key"] == "r4"]
            got = self.local(jp, version, "r4", kind="skip", text="пропущено")
            self.assertFalse(got["accepted"][0].get("stored", True), got)
            self.assertIn("пропуск не меняет применённый ответ", got["accepted"][0].get("note", ""), got)
            place = self.places(jp)["r4"]
            self.assertEqual((place["state"], place["effective"]["answer_id"]), ("ready", first))
            state = review_pack.answers_state(jp)
            self.assertEqual(state["answers"]["r4"]["answer_id"], first)
            self.assertEqual(state["applied_answers"]["r4"], ["option", TOT, None])
            core_apply.apply_answers(jp, md)
            self.assertIn("тот", self.texts(jp))
            self.assertEqual([d["decision_id"] for d in self.rows(jp)[1] if d["place_key"] == "r4"],
                             decisions_before)

    def test_derive_shows_in_force_skip_withdrawn_by_intermediate_restore(self):
        """Шаг B, замечание приёмки PR №385 (ветка derive-пропусков): единственный ответ места — пропуск автора;
        решение в силе ссылается на него, а промежуточный возврат уже записал его в withdraw (цепочка
        R1 -> R0 -> R1 для этого ответа). derive показывает карточку отвеченной пропуском, а не теряет её."""
        rows = [
            {"answer_id": "s1", "place_key": "r4", "place_uid": "u4", "pack_version": "v", "card_rev": 1,
             "seq": 1, "state": "submitted", "source": "local", "author_kind": "human", "author_user_id": "u1",
             "payload": {"kind": "skip", "text": "пропущено", "ts": "2026-01-01T00:00:00+00:00"}},
            {"answer_id": "w1", "place_key": "r4", "place_uid": "u4", "pack_version": "v", "card_rev": 1,
             "seq": 2, "state": "submitted", "source": "restore", "author_kind": "human", "author_user_id": "u1",
             "payload": {"kind": storage.WITHDRAW_KIND, "answer_ids": ["s1"]}},
        ]
        decisions = [{"decision_id": "d1", "place_key": "r4", "place_uid": "u4", "kind": "applied",
                      "answer_ids": ["s1"], "outcome": {"outcome": "applied", "answer_id": "s1"}}]
        state = {"manifest": {"version": "v", "items": [{"id": "r4", "place_uid": "u4"}]},
                 "_answer_rows": rows, "_decision_rows": decisions,
                 "in_force": {"r4": "d1"}, "decisions": ["d1"]}
        result = review_answers.derive(state)
        self.assertEqual(result["places"]["r4"]["state"], "none")
        self.assertEqual((result["answers"]["r4"]["kind"], result["answers"]["r4"]["answer_id"]),
                         ("skip", "s1"))
        self.assertEqual(result["applied_answers"]["r4"], ["skip", None, None])

    def test_restore_repeat_same_operation_and_in_force_not_withdrawn(self):
        """Шаг B: ответ решения в силе возвращаемой ревизии не снимается; повтор того же operation_id
        возврата ничего не добавляет; FK и validate_copy копии целы."""
        with files() as (jp, md, version):
            self.local(jp, version, "r4", option=TOT)
            core_apply.apply_answers(jp, md)
            source, review = self.revisions(jp)
            first = next(r["answer_id"] for r in self.rows(jp)[0]
                         if r["place_key"] == "r4" and r["state"] == "submitted")
            self.local(jp, version, "r4", option=KEEP)
            core_apply.apply_answers(jp, md)
            self.assertNotIn("тот", self.texts(jp))
            store, binding = recordings.open_for_document(jp)
            rid = binding["recording_id"]
            expected = dict(store.db.execute(
                "SELECT source_revision, review_revision FROM recordings WHERE recording_id=?",
                (rid,)).fetchone())
            args = (rid, source, review, expected, str(uuid.uuid4()),
                    recordings.operation_context(store, "human"))
            first_result = store.restore_with_document(*args, root_id=binding["root_id"],
                                                       generated_at="restore-repeat")
            second_result = store.restore_with_document(*args, root_id=binding["root_id"],
                                                        generated_at="restore-repeat")
            self.assertEqual(first_result, second_result)
            recordings.materialize_recording(store, rid)
            self.assertEqual(store.db.execute("PRAGMA foreign_key_check").fetchall(), [])
            copy_path = jp.parent / "copy.sqlite3"
            store.backup(copy_path)
            store.close()
            self.assertIn("тот", self.texts(jp))
            rows = self.rows(jp)[0]
            self.assertNotIn(first, self._withdraw_ids(rows))
            self.assertEqual(len([r for r in rows if r["payload"].get("kind") == storage.WITHDRAW_KIND]), 1)
            place = self.places(jp)["r4"]
            self.assertEqual((place["state"], place["effective"]["answer_id"]), ("ready", first))
            self.assertEqual(storage.validate_copy(copy_path)["integrity"], "ok")

    def test_laptop_answer_same_as_waiting_cloud_confirms_it(self):
        """O373-2 (а): облако «тот» ждёт подтверждения; человек на ноутбуке отвечает так же (страница ставит метку) —
        строка подтверждения ответа облака, место готово, «Применить» применяет его с подтвердившим."""
        with files() as (jp, md, version):
            self.cloud(jp, version, "r4", "pa", option=TOT)
            self.assertEqual(self.places(jp)["r4"]["state"], "waiting")
            label = review_pack.places_report(jp)["labels"]["r4"]
            got = self.local(jp, version, "r4", option=TOT, seen_place_seq=label)
            self.assertTrue(got["accepted"][0].get("confirmed"), got)
            cloud_id = next(r["answer_id"] for r in self.rows(jp)[0] if r["payload"].get("page_id") == "pa")
            self.assertEqual([r["confirms_answer_id"] for r in self.rows(jp)[0] if r.get("confirms_answer_id")],
                             [cloud_id])
            self.assertEqual(self.places(jp)["r4"]["state"], "ready")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            [applied] = [d for d in self.rows(jp)[1] if d["kind"] == "applied" and d["place_key"] == "r4"]
            self.assertEqual(applied["outcome"]["answer_id"], cloud_id)
            self.assertTrue(applied["outcome"].get("confirmed_by"), applied["outcome"])

    def test_laptop_answer_different_from_waiting_cloud_decides(self):
        """O373-2 (б): облако «тот» ждёт подтверждения; человек отвечает «как есть» — выбор, место готово одним
        ответом, без второго нажатия."""
        with files() as (jp, md, version):
            self.cloud(jp, version, "r4", "pa", option=TOT)
            label = review_pack.places_report(jp)["labels"]["r4"]
            got = self.local(jp, version, "r4", option=KEEP, seen_place_seq=label)
            self.assertTrue(got["accepted"][0].get("choice"), got)
            place = self.places(jp)["r4"]
            self.assertEqual((place["state"], place["effective"]["payload"]["option"]), ("ready", KEEP))
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.outcomes(rep)["r4"]["outcome"], "applied")
            self.assertNotIn("тот", self.texts(jp))


if __name__ == "__main__":
    unittest.main()
