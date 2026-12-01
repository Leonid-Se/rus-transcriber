"""Слова карточек после правок текста: word_ids и подсветка остаются на тех же словах (проверка 01.12.2026).

Сцена из отчёта ops `2026-12-01-review-0611-links-and-context.md`: после правок текста у мест и карточек
сдвинулись привязки, подсветка попала на чужие реплики. На нынешнем main не воспроизводится: привязка идёт по
стойким word_id (`transcript._find_span`), а не по номерам `seg/w1/w2`. Тест закрепляет это для замены одного слова
несколькими, удаления и смены говорящего на отрезке, и для карточки, дописанной уже после правок. Данные синтетические.
"""
import copy
import unittest

import review_pack
import test_pause_buttons_short_answers as six
import transcript
from test_pause_buttons_short_answers import files, word

core = six.core


def segment(speaker, words):
    return {"start": words[0]["s"], "end": words[-1]["e"], "label": "speaker-1" if speaker == "Анна" else "speaker-2",
            "speaker": speaker, "text": " ".join(w["w"] for w in words), "words": words}


def place(rid, w, speaker, seg, k):
    return {"id": rid, "status": "open", "t": w["s"], "t1": w["s"], "t2": w["s"], "speaker": speaker,
            "reasons": ["conf"], "text": w["w"], "word_ids": [w["word_id"]], "seg": seg, "w1": k, "w2": k + 1}


A = [word(f"a{i}", t, 0.5 + i * 0.4) for i, t in enumerate("раз два три четыре пять".split())]
B = [word(f"b{i}", t, 5.0 + i * 0.4) for i, t in enumerate("шесть семь восемь девять десять".split())]
C = [word(f"c{i}", t, 10.0 + i * 0.4) for i, t in enumerate("одиннадцать двенадцать тринадцать".split())]


def data():
    result = six.result()
    result["speakers"], result["speaker_labels"] = ["Анна", "Борис"], ["speaker-1", "speaker-2"]
    result["segments"] = [segment("Анна", copy.deepcopy(A)), segment("Борис", copy.deepcopy(B)),
                          segment("Анна", copy.deepcopy(C))]
    result["review"] = [place("r1", A[3], "Анна", 0, 3), place("r2", B[2], "Борис", 1, 2),
                        place("r3", C[1], "Анна", 2, 1)]
    return result


QUESTIONS = [{"id": rid, "question": "Проверьте", "recommended": 0, "options": [six.AS_IS]}
             for rid in ("r1", "r2", "r3")]
EXPECTED = {"r1": "четыре", "r2": "восемь", "r3": "двенадцать"}


class CardWordsAfterEdits(six.Case):
    def assert_cards_on_their_words(self, jp, skip=()):
        by_id = {w["word_id"]: w["w"] for w in self.flat(jp) if w.get("word_id")}
        for item in review_pack.manifest(jp)["items"]:
            if item["id"] in skip:
                continue
            self.assertEqual([by_id.get(i) for i in item["word_ids"]], [EXPECTED[item["id"]]], item["id"])
        for row in transcript.load(jp)["review"]:
            if row["id"] in skip:
                continue
            self.assertEqual([by_id.get(i) for i in row["word_ids"]], [EXPECTED[row["id"]]], row["id"])
            # слова места по нынешней стенограмме — те же, а не соседние
            self.assertEqual(transcript.place_current_text(transcript.load(jp), row), EXPECTED[row["id"]])

    def test_edits_do_not_move_cards_to_foreign_words(self):
        with files("sqlite", data(), QUESTIONS) as (jp, md, version):
            self.assert_cards_on_their_words(jp)
            core.edit_span_files(jp, md, A[1]["s"], A[1]["s"], "два с половиной ещё слова", by="human")   # 1 -> 4 слова
            self.assert_cards_on_their_words(jp)
            core.edit_span_files(jp, md, A[4]["s"], A[4]["s"], "", by="human")                          # удаление
            self.assert_cards_on_their_words(jp)
            core.edit_span_files(jp, md, B[0]["s"], B[0]["s"], "шесть и ещё", by="human", speaker="Анна")  # смена говорящего
            self.assert_cards_on_their_words(jp)

    def test_card_added_after_edits_is_built_on_current_words(self):
        with files("sqlite", data(), QUESTIONS) as (jp, md, version):
            core.edit_span_files(jp, md, A[1]["s"], A[1]["s"], "два с половиной ещё слова", by="human")
            doc = transcript.load(jp)
            doc["review"].append(place("r4", C[2], "Анна", 2, 2))
            doc["review"][-1].pop("seg"), doc["review"][-1].pop("w1"), doc["review"][-1].pop("w2")
            transcript.save(doc, jp, md)
            review_pack.append_cards(jp, [{"id": "r4", "question": "Проверьте", "options": [six.AS_IS]}], actor="system")
            item = next(i for i in review_pack.manifest(jp)["items"] if i["id"] == "r4")
            by_id = {w["word_id"]: w["w"] for w in self.flat(jp) if w.get("word_id")}
            self.assertEqual([by_id[i] for i in item["word_ids"]], ["тринадцать"])
            self.assertIn("⟦тринадцать⟧", item["reply"])
            self.assertIn("с половиной ещё слова", item["before"])      # контекст собран из нынешнего текста

    def test_agent_edit_does_not_move_cards(self):
        with files("sqlite", data(), QUESTIONS) as (jp, md, version):
            core.edit_span_files(jp, md, A[1]["s"], A[1]["s"], "два с половиной ещё слова", by="claude")
            self.assert_cards_on_their_words(jp)

    def test_deleting_the_place_word_itself_leaves_other_cards_and_refuses_its_answer(self):
        questions = [dict(q, options=[six.AS_IS, {"label": "Заменить", "decision": {"text": "четыре с плюсом"}}])
                     if q["id"] == "r1" else q for q in QUESTIONS]
        with files("sqlite", data(), questions) as (jp, md, version):
            self.press(jp, version, "Заменить", "r1")
            core.edit_span_files(jp, md, A[3]["s"], A[3]["s"], "", by="human")          # слово места r1 удалено
            self.assertNotIn("word_ids", self.place_of(jp, "r1"))                        # ссылки не осталось
            self.assert_cards_on_their_words(jp, skip=("r1",))                           # соседние места на месте
            rep = core.apply_answers_files(jp, md)
            self.assertNotEqual(self.outcomes(rep)["r1"]["outcome"], "applied", rep["outcomes"])
            self.assertNotIn("четыре с плюсом", self.texts(jp))
            self.assert_cards_on_their_words(jp, skip=("r1",))

    def test_apply_with_replacement_by_three_words_keeps_other_cards(self):
        questions = [dict(q, recommended=1, options=[six.AS_IS, {"label": "Заменить", "decision": {"text": "восемь с половиной штук"}}])
                     if q["id"] == "r2" else q for q in QUESTIONS]
        with files("sqlite", data(), questions) as (jp, md, version):
            self.press(jp, version, "Заменить", "r2")
            rep = core.apply_answers_files(jp, md)
            self.assertEqual(self.outcomes(rep)["r2"]["outcome"], "applied", rep["outcomes"])
            self.assertIn("с половиной штук", " ".join(self.texts(jp)))
            self.assert_cards_on_their_words(jp, skip=("r2",))
            by_id = {w["word_id"]: w["w"] for w in self.flat(jp) if w.get("word_id")}
            self.assertEqual([by_id[i] for i in self.place_of(jp, "r2")["word_ids"]],
                             ["восемь", "с", "половиной", "штук"])                       # место взяло все новые слова

    def test_rebuild_after_edits_builds_cards_on_current_words(self):
        with files("sqlite", data(), QUESTIONS) as (jp, md, version):
            core.edit_span_files(jp, md, A[1]["s"], A[1]["s"], "два с половиной ещё слова", by="human")
            review_pack.build(jp, copy.deepcopy(QUESTIONS))                  # полная пересборка пакета
            self.assert_cards_on_their_words(jp)
            item = next(i for i in review_pack.manifest(jp)["items"] if i["id"] == "r1")
            self.assertIn("с половиной ещё слова", item["reply"])                         # контекст — из нынешнего текста
            self.assertIn("⟦четыре⟧", item["reply"])


if __name__ == "__main__":
    unittest.main()
