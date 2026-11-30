"""Защитные проверки, оставшиеся без теста после удаления файлового режима (Ш-2, PR 310; находка 1 проверки).

Три места, где правка не ловилась ни одним тестом (нарочные поломки M1, M6, M7):
- `review_pack.legacy_answer_revision_conflicts` не считает конфликтом место-пропуск, у которого в пакете
  записаны `word_ids` (M1);
- `transcript.save` отказывает, если `recording_id` данных не совпадает с записью по пути (M6);
- `conspect.rerender` записывает в свёртку ревизию разбора, прочитанную ДО загрузки стенограммы (M7).
Синтетика, песочница базы теста; облака и аудио нет."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import conspect
import review_pack
import test_overlap_unmeasured as overlap
import transcript
import db_record as DB


class LegacyAnswerConflictsTests(unittest.TestCase):
    """Чтение пакета старого формата: какие карточки сверяются со словами (M1)."""

    CURRENT = {"segments": [{"speaker": "Спикер 1", "words": [{"word_id": "w1", "w": "да"}]}]}
    ANSWER = {"kind": "option", "option": 0}

    def conflicts(self, items, applied=None, answers=None):
        manifest = {"items": items}
        state = {"answers": answers if answers is not None else {it["id"]: dict(self.ANSWER) for it in items},
                 "applied_answers": applied or {}}
        return review_pack.legacy_answer_revision_conflicts(self.CURRENT, manifest, state)

    def test_missing_words_of_a_regular_card_are_a_conflict(self):
        self.assertEqual(self.conflicts([{"id": "r1", "word_ids": ["w404"]}]),
                         {"r1": review_pack.WORDS_CHANGED})

    def test_existing_words_are_not_a_conflict(self):
        self.assertEqual(self.conflicts([{"id": "r1", "word_ids": ["w1"]}]), {})

    def test_gap_place_is_not_checked_even_when_the_pack_stored_word_ids(self):
        # у пропуска word_ids пакета не читаются (как в answer_revision_conflicts): ответ ищет слова по паузе
        gap = {"id": "gap", "reasons": ["missed"], "word_ids": ["w404"]}
        self.assertEqual(self.conflicts([gap]), {})
        self.assertEqual(self.conflicts([gap, {"id": "r1", "word_ids": ["w404"]}]),
                         {"r1": review_pack.WORDS_CHANGED})

    def test_old_card_without_ids_applied_answer_and_other_edition_are_skipped(self):
        items = [{"id": "old"},                                           # без word_ids: ответ ищет место по времени
                 {"id": "empty", "word_ids": []},
                 {"id": "done", "word_ids": ["w404"]},                    # уже применён
                 {"id": "newer", "rev": 2, "word_ids": ["w404"]}]         # ответ относится к первой редакции
        self.assertEqual(self.conflicts(items, applied={"done": "подпись"}), {})
        self.assertEqual(self.conflicts([{"id": "no-answer", "word_ids": ["w404"]}], answers={}), {})


class SaveRecordingIdTests(unittest.TestCase):
    """transcript.save не пишет данные другой записи по пути этой (M6)."""

    def test_foreign_recording_id_is_refused_and_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as directory:
            jp, md, _ = DB.new_record(self, DB.EMPTY, directory, "demo")
            before = transcript.load(jp)
            foreign = dict(before, recording_id="чужая-запись")
            with self.assertRaisesRegex(RuntimeError, "recording_id"):
                transcript.save(foreign, jp, md)
            after = transcript.load(jp)
            self.assertEqual((after["recording_id"], after["source_revision"], after["review_revision"]),
                             (before["recording_id"], before["source_revision"], before["review_revision"]))


class RerenderReviewRevisionTests(unittest.TestCase):
    """Свёртка помнит ревизию разбора, прочитанную до загрузки стенограммы (M7): если разбор изменится между
    чтением и загрузкой, следующая проверка (`recordings.refresh_conspects`) пересоберёт свёртку."""

    def test_rerender_stores_the_review_revision_read_before_the_transcript(self):
        with tempfile.TemporaryDirectory() as directory:
            source = {k: v for k, v in overlap.agent_data(None).items() if k not in ("recording_id", "source_revision")}
            jp, _, rid = DB.new_record(self, source, directory, "demo")
            conspect.save_linked(jp, "агент", "Итог: Спикер 1: «йота каппа лямбда мю».")
            real_load = transcript.load

            def load_after_review_change(path):
                data = real_load(path)
                data["review_revision"] = data["review_revision"] + 1      # разбор «изменился» после чтения ревизии
                return data

            with mock.patch.object(transcript, "load", side_effect=load_after_review_change):
                conspect.rerender(jp, "агент")
            store = DB.open_db()
            try:
                current = store.get_current(rid)["review"]["revision"]
                saved = store.list_conspects(rid)[0]["payload"]
            finally:
                store.close()
            self.assertEqual(saved["assembly_review_revision"], current)
            self.assertNotEqual(saved["assembly_review_revision"], current + 1)


if __name__ == "__main__":
    unittest.main()
