"""Правки разбора по сессии разбора 09.11.2026, на выдуманных словах и именах (Анна, Борис):
говорящий вставки без «Имя:», правка человека целиком (наложение, автоудаление, повтор), опечатки только
для обычных слов, написание чисел и версий, подсказки словаря, правка отрезка, повторное открытие места,
фильтры списка мест, общий словарь без group."""
import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-data-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
_OLD_ENV = os.environ.get("RUS_TRANSCRIBER_DATA")
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_record as DB  # noqa: E402
import freeform as F  # noqa: E402
import transcript as T  # noqa: E402

NAMES = ["Анна", "Борис"]


def setUpModule():
    """База модуля — одна на все тесты, во временной папке (`paths.STATE_DB` подменён до `tearDownModule`).
    Записи тестов не пересекаются: у каждой `Case` своя папка с аудио, свой `recording_id` и пути. Отдельная база
    на каждый `Case` проверена и отвергнута: модуль идёт 43 с вместо 17 с (создание базы на каждый из ~60 тестов)."""
    global _DB_PATCH
    _DB_PATCH = mock.patch.object(DB.paths, "STATE_DB", Path(_TMP) / "module-db.sqlite3")
    _DB_PATCH.start()


def tearDownModule():
    _DB_PATCH.stop()


# Поля документа в базе, которые законно меняются при подготовке пакета и при «Применить»: счётчики версий и
# состояние пакета карточек (ответы, события применения, снимки отмены, вопросы).
VERSION_FIELDS = ("source_revision", "review_revision", "document_revision")
PACK_STATE_FIELDS = ("answers", "applications", "conflicts", "question_version", "questions", "rejected", "undo")


def body(data):
    """Весь документ записи без `VERSION_FIELDS` и `PACK_STATE_FIELDS`: сравнивается всё, что человек видит
    (реплики, места, правки, словарь, говорящие, качество…), кроме перечисленного."""
    skip = set(VERSION_FIELDS) | set(PACK_STATE_FIELDS)
    return {k: v for k, v in data.items() if k not in skip}


def W(text, t0, step=0.3, dur=0.25):
    return [{"w": w, "s": round(t0 + i * step, 2), "e": round(t0 + i * step + dur, 2), "c": 0.9}
            for i, w in enumerate(text.split())]


def seg(spk, words):
    return {"speaker": spk, "label": spk, "start": words[0]["s"], "end": words[-1]["e"],
            "text": " ".join(w["w"] for w in words), "words": words}


def item(rid, t1, t2, spk, text="", reasons=("asr",)):
    return {"id": rid, "t": t1, "t1": t1, "t2": t2, "speaker": spk, "text": text, "reasons": list(reasons),
            "status": "open"}


class Case:
    """Запись в базе модуля (во временной папке) + применение свободных ответов как в apply_free."""

    def __init__(self, segments, review):
        self.d = Path(tempfile.mkdtemp(dir=_TMP))
        data = {"file": "C:/rec/x.mp3", "duration": "00:01:00", "speakers": NAMES, "segments": segments,
                "review": review, "edits": []}
        self.json, self.md, _ = DB.new_record(None, data, self.d)     # запись в базе (У-2а), не файлом без базы

    def answer(self, answers, vocab_words=()):
        data = T.load(self.json)
        man = {"items": [{k: v for k, v in r.items()} for r in data["review"] if r["id"] in answers]}
        free = {k: {"text": v, "ts": "2026-11-09T10:00:00"} for k, v in answers.items()}
        edits, reports, closed, _ = F.plan(man, free, data, vocab_words)
        out, rep = T.apply_word_edits(self.json, self.md, edits, by="human", closed=closed,
                                      answers={k: v for k, v in answers.items()})
        human = [r for r in reports if r.get("human")]
        if human:
            T.apply_review(self.json, self.md, [{"id": r["id"], "status": "human", "note": r["human"]}
                                                for r in human], by="human")
            out = T.load(self.json)
        return out, rep, {r["id"]: r for r in reports}

    def lines(self, data=None):
        data = data or T.load(self.json)
        return [f"{s['speaker']}: {s['text']}" for s in data["segments"]]


class InsertSpeaker(unittest.TestCase):
    def test_unlabelled_insert_continues_reply_of_preceding_words(self):
        # «Просто оно того не стоит, это время» — «это время» продолжает реплику Бориса
        c = Case([seg("Борис", W("Просто оно того не стоит.", 10.0)), seg("Анна", W("Да.", 13.0))],
                 [item("r100", 11.2, 11.2, "Борис", "стоит.")])
        data, rep, reps = c.answer({"r100": "Просто оно того не стоит, это время."})
        self.assertEqual(c.lines(data)[0], "Борис: Просто оно того не стоит, это время.")
        self.assertEqual(c.lines(data)[1], "Анна: Да.")
        log = data["edits"][-1]
        self.assertEqual(log["after"]["speaker"], "Борис")
        self.assertTrue(all(not x.startswith("?") for x in reps["r100"]["inserted"]))

    def test_insert_at_reply_boundary_goes_to_speaker_before_it(self):
        c = Case([seg("Анна", W("я пришла", 0.0)), seg("Борис", W("ну и что", 1.0))],
                 [item("r1", 0.3, 1.0, "Анна", "пришла ну")])
        data, _, _ = c.answer({"r1": "я пришла вчера ну и что"})
        self.assertEqual(c.lines(data), ["Анна: я пришла вчера", "Борис: ну и что"])

    def test_missed_speech_without_speaker_goes_to_human(self):
        c = Case([seg("Анна", W("раз два", 0.0)), seg("Борис", W("три", 5.0))],
                 [item("r2", 2.0, 3.0, None, "", reasons=("missed",))])
        data, rep, reps = c.answer({"r2": "что-то тихое"})
        self.assertIn("говорящего", reps["r2"]["human"])
        r2 = next(i for i in data["review"] if i["id"] == "r2")
        self.assertEqual(r2["status"], "human")
        self.assertEqual(c.lines(data), ["Анна: раз два", "Борис: три"])     # ничего не вставлено


class HumanEditWhole(unittest.TestCase):
    def test_insert_after_its_anchor_not_by_estimated_time(self):
        # «Анна: и он у нас»: «у нас» — внутри реплики Анны, а не после «Борис: Ну,»
        c = Case([seg("Анна", W("и он", 262.0)), seg("Борис", [{"w": "Ну,", "s": 262.5, "e": 262.7, "c": 0.8}])],
                 [item("r57", 262.0, 262.3, "Анна", "и он")])
        data, _, _ = c.answer({"r57": "Анна: и он у нас"})
        self.assertEqual(c.lines(data), ["Анна: и он у нас", "Борис: Ну,"])

    def test_foreign_word_inside_reply_moves_after_it_as_overlap(self):
        c = Case([seg("Анна", W("и он", 0.0)), seg("Борис", W("Ну,", 0.55)), seg("Анна", W("у нас", 0.9))],
                 [item("r57", 0.0, 1.2, "Анна", "и он Ну, у нас")])
        data, rep, reps = c.answer({"r57": "Анна: и он у нас"})
        self.assertEqual(c.lines(data), ["Анна: и он у нас", "Борис: Ну,"])
        self.assertTrue(data["segments"][1].get("overlap"))
        self.assertIn("одновременно", T.render_md(data, text_only=True))
        self.assertEqual(reps["r57"]["overlap"], ["Борис: Ну,"])

    def test_same_speaker_word_not_named_inside_reply_is_deleted(self):
        c = Case([seg("Анна", W("и он он у нас", 0.0))], [item("r3", 0.0, 1.2, "Анна", "и он он у нас")])
        data, rep, reps = c.answer({"r3": "Анна: и он у нас"})
        self.assertEqual(c.lines(data), ["Анна: и он у нас"])
        self.assertEqual(rep["delete"], 1)
        self.assertFalse(rep["proposed_delete"])

    def test_duplicate_of_inserted_word_is_removed(self):
        # модель услышала «нас» позже, после Бориса; человек: «и он у нас» — «нас» в аудио одно
        c = Case([seg("Анна", W("и он", 0.0)), seg("Борис", W("Ну, слушай, давай", 0.6)),
                  seg("Анна", [{"w": "нас", "s": 1.6, "e": 1.8, "c": 0.5}])],
                 [item("r4", 0.0, 0.3, "Анна", "и он")])
        data, rep, reps = c.answer({"r4": "Анна: и он у нас"})
        self.assertEqual(c.lines(data), ["Анна: и он у нас", "Борис: Ну, слушай, давай"])
        self.assertEqual(reps["r4"]["deleted"], ["нас"])

    def test_word_at_boundary_of_two_replies_is_only_proposed(self):
        c = Case([seg("Анна", W("я тут", 0.0)), seg("Борис", W("эээ а я там", 0.7))],
                 [item("r5", 0.0, 1.6, "Анна", "я тут эээ а я там")])
        data, rep, _ = c.answer({"r5": "Анна: я тут Борис: а я там"})
        self.assertIn("эээ", " ".join(c.lines(data)))
        self.assertEqual([d["word"] for d in rep["proposed_delete"]], ["эээ"])

    def test_card_is_not_applied_partially(self):
        c = Case([seg("Анна", W("раз два три", 0.0))], [item("r6", 0.0, 0.6, "Анна", "раз два три")])
        edits = [{"op": "replace", "t": 0.0, "w": "раз", "text": "один", "card": "r6"},
                 {"op": "replace", "t": 9.99, "w": "нет", "text": "ноль", "card": "r6"}]
        data, rep = T.apply_word_edits(c.json, c.md, edits, by="human", answers={"r6": "один два ноль"})
        self.assertEqual(c.lines(data), ["Анна: раз два три"])
        self.assertIn("r6", rep["failed"])
        r6 = next(i for i in data["review"] if i["id"] == "r6")
        self.assertEqual(r6["status"], "human")
        self.assertIn("не применён", r6["note"])


class Typos(unittest.TestCase):
    def test_typo_fixed_only_for_ordinary_lowercase_words(self):
        w = {"w": "прикольно", "alt": "", "alt_whisper": ""}
        self.assertEqual(F.fix_typo("приколько", w, frozenset(), frozenset())[0], "прикольно")
        for raw, model in (("Quartzline", "Kwartzline"), ("ПРИКОЛЬКО", "ПРИКОЛЬНО"), ("Приколько", "Прикольно"),
                           ("v2.19", "v2.18"), ("1-ая", "1-ой"), ("Вереск", "Верес")):
            self.assertEqual(F.fix_typo(raw, {"w": model}, frozenset(), frozenset())[0], raw, raw)
        self.assertEqual(F.fix_typo("берёзк", {"w": "берёзка"}, frozenset(), frozenset({"берёзк"}))[0], "берёзк")

    def test_human_spelling_of_name_and_version_wins_across_whole_phrase(self):
        # место разбора — только «Kwartzline», а человек написал всю фразу: «2.19.3» тоже применяется
        c = Case([seg("Борис", W("Это Kwartzline Pro 219.3 и всё", 0.0))], [item("r88", 0.3, 0.3, "Борис", "Kwartzline")])
        data, rep, reps = c.answer({"r88": "Это Quartzline Pro 2.19.3"})
        self.assertEqual(c.lines(data), ["Борис: Это Quartzline Pro 2.19.3 и всё"])
        self.assertFalse(reps["r88"]["typos"])

    def test_answer_wider_than_window_extends_it(self):
        words = W("один два три четыре пять шесть семь восемь девять десять", 0.0, step=1.0)
        c = Case([seg("Борис", words)], [item("r9", 8.0, 8.0, "Борис", "девять")])
        data, _, _ = c.answer({"r9": "два три четыре пять шесть семь восемь девять десять"})
        self.assertEqual(c.lines(data), ["Борис: один два три четыре пять шесть семь восемь девять десять"])
        c2 = Case([seg("Борис", W("один Два три четыре пять шесть семь восемь девять", 0.0, step=1.0))],
                  [item("r9", 8.0, 8.0, "Борис", "девять")])
        data, _, _ = c2.answer({"r9": "один два три четыре пять шесть семь восемь девятый"})
        self.assertEqual(c2.lines(data), ["Борис: один два три четыре пять шесть семь восемь девятый"])


class VocabSuggestions(unittest.TestCase):
    def test_function_and_ordinary_words_are_not_suggested(self):
        data = {"speakers": NAMES, "segments": [seg("Борис", W("по тетрадями и тетрадями", 0.0))]}
        for wd in ("Если", "Есть", "Это", "Анна", "Тетрадями", "на"):
            self.assertFalse(T.vocab_candidate(wd, data), wd)
        for wd in ("Quartzline", "Лисотека"):
            self.assertTrue(T.vocab_candidate(wd, data), wd)

    def test_with_morphology_common_nouns_are_not_names(self):
        import freeform
        if not freeform._morph():
            self.skipTest("нет pymorphy3")
        # «Вереск» — обычное слово (растение): совпадает с названием — только через replace_if, не подсказкой
        self.assertFalse(T.vocab_candidate("Вереск"))
        self.assertFalse(T.vocab_candidate("Тетрадями"))
        self.assertTrue(T.vocab_candidate("Москва"))
        self.assertTrue(T.vocab_candidate("Лисотека"))

    def test_suggestions_from_answers_have_ready_entry(self):
        c = Case([seg("Борис", W("ну если Kwartzline тут", 0.0))], [item("r1", 0.6, 0.6, "Борис", "Kwartzline")])
        data, _, _ = c.answer({"r1": "ну Если Quartzline тут"})
        sug = [v["to"] for v in data.get("vocab_suggestions") or []]
        self.assertIn("Quartzline", sug)
        self.assertNotIn("Если", sug)
        self.assertEqual(next(v for v in data["vocab_suggestions"] if v["to"] == "Quartzline")["add"],
                         {"terms": ["Quartzline"]})

    def test_apply_review_pair_gives_replace_entry(self):
        c = Case([seg("Борис", W("это Kwartzline", 0.0))], [item("r1", 0.3, 0.3, "Борис", "Kwartzline")])
        _, rep = T.apply_review(c.json, c.md, [{"id": "r1", "text": "Quartzline"}])
        s = next(v for v in rep["vocab_suggestions"] if v["to"] == "Quartzline")
        self.assertEqual(s["add"], {"replace": {"Kwartzline": "Quartzline"}})
        # обычное слово (без pymorphy3 — встречается в стенограмме со строчной) в словарь не предлагается
        c2 = Case([seg("Борис", W("тетрадями это тетрадь", 0.0))], [item("r1", 0.6, 0.6, "Борис", "тетрадь")])
        _, rep2 = T.apply_review(c2.json, c2.md, [{"id": "r1", "text": "Тетрадями"}])
        self.assertFalse([v for v in rep2["vocab_suggestions"] if v["to"] == "Тетрадями"])


class SpanAndReopen(unittest.TestCase):
    def _case(self):
        return Case([seg("Борис", W("версия 219.3 готова", 0.0)), seg("Анна", W("ага", 2.0))],
                    [item("r1", 0.3, 0.3, "Борис", "219.3"), item("r2", 2.0, 2.0, "Анна", "ага")])

    def test_edit_span_text_and_speaker(self):
        c = self._case()
        data, rep = T.edit_span(c.json, c.md, 0.3, 0.3, "2.19.3", note="версия по экрану", by="human")
        self.assertEqual(c.lines(data)[0], "Борис: версия 2.19.3 готова")
        self.assertEqual(rep["resolved"], ["r1"])
        self.assertEqual(data["edits"][-1]["note"], "правка отрезка: версия по экрану")
        data, _ = T.edit_span(c.json, c.md, 2.0, 2.0, "ага", speaker="Борис", by="claude")
        self.assertEqual(c.lines(data), ["Борис: версия 2.19.3 готова ага"])

    def test_edit_span_insert_delete_and_errors(self):
        c = self._case()
        with self.assertRaises(ValueError):
            T.edit_span(c.json, c.md, 5.0, 6.0, "тихо", by="claude")             # нет слов и нет говорящего
        with self.assertRaises(ValueError):
            T.edit_span(c.json, c.md, 0.0, 0.3, "x", speaker="Глеб", by="claude")   # нет такого участника
        data, _ = T.edit_span(c.json, c.md, 5.0, 6.0, "тихо сказала", speaker="Анна", by="claude")
        self.assertEqual(c.lines(data)[-1], "Анна: ага тихо сказала")
        data, _ = T.edit_span(c.json, c.md, 0.6, 0.6, "", by="claude")
        self.assertEqual(c.lines(data)[0], "Борис: версия 219.3")

    def test_reopen(self):
        c = self._case()
        T.apply_review(c.json, c.md, [{"id": "r1"}, {"id": "r2", "status": "human", "note": "неразборчиво"}])
        data, rep = T.reopen(c.json, c.md, ["r1", "r2", "r99"])
        self.assertEqual(rep["reopened"], ["r1", "r2"])
        self.assertEqual(rep["unknown"], ["r99"])
        self.assertTrue(all(i["status"] == "open" and "note" not in i for i in data["review"]))
        self.assertFalse(data["review_done"])


class AnswerIntegrity(unittest.TestCase):
    def test_reverted_edit_is_not_a_human_confirmation(self):
        import voices
        word = {"w": "одно", "s": 0.0, "e": 1.0, "by": "human",
                "provenance": {"speaker": {"by": "human"}}}
        data = {"names_confirmed": True, "segments": [seg("Анна", [word])],
                "edits": [{"id": "r1", "by": "human", "reverted": True,
                           "before": {"speaker": "Борис"}, "after": {"speaker": "Анна"},
                           "pairs": [["Борис", "Анна"]]}]}
        self.assertEqual(voices._spans(data, True)[0][3], True)
        self.assertEqual(voices._human_pairs(data), {})
        self.assertFalse(voices.has_human_edits(data))
        data["edits"][0].pop("reverted")
        self.assertTrue(voices.has_human_edits(data))

    def test_batch_free_answers_get_individual_undo(self):
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("одно два", 0.0))],
                 [item("r1", 0.0, 0.0, "Анна", "одно"), item("r2", 0.3, 0.3, "Анна", "два")])
        before = T.load(c.json)
        DB.set_pack(c.json, {"version": "v1", "items": [dict(x) for x in before["review"]]}, {
            "r1": {"id": "r1", "kind": "free", "text": "первое", "source": "test", "actor_kind": "human",
                   "ts": "2026-01-01"},
            "r2": {"id": "r2", "kind": "free", "text": "второе", "source": "test", "actor_kind": "human",
                   "ts": "2026-01-01"}})
        with patch.object(core, "job_json", return_value=(c.json, c.md)):
            result = core.apply_answers("demo")
            self.assertEqual(sorted(result["free_text"]["successful_ids"]), ["r1", "r2"])
            for rid in ("r1", "r2"):
                store = P.answers_state(c.json)
                store["answers"][rid].update(kind="revert", ts="2026-01-02")
                P._write_answers(c.json, store)
                self.assertEqual(core.apply_answers("demo")["reverted"], [rid])
        after = T.load(c.json)
        self.assertEqual(after["segments"], before["segments"])
        self.assertFalse(any(w.get("by") == "human" for s in after["segments"] for w in s["words"]))

    def test_free_answers_report_keeps_details_of_all_parts(self):
        import core
        merged = core._merge_free_reports([
            {"successful_ids": ["r1"], "not_found": [], "cards": [{"id": "r1"}],
             "conflicts": [], "left_to_human": [], "proposed_delete": [], "vocab_suggestions": [],
             "closed_via": {"r1": "free"}, "failed": {}, "counts": {"relabel": 0, "replace": 1, "insert": 0},
             "conspects": {"a": 1}},
            {"successful_ids": [], "not_found": ["r2"], "cards": [{"id": "r2"}],
             "conflicts": [{"word": "два", "cards": ["r2"]}],
             "left_to_human": [{"id": "r2", "why": "не понят"}], "proposed_delete": [{"card": "r2"}],
             "vocab_suggestions": [{"from": "два"}], "closed_via": {}, "failed": {"r2": "слово не найдено"},
             "counts": {"relabel": 1, "replace": 2, "insert": 3}, "conspects": {"b": 2}}])
        self.assertEqual(merged["successful_ids"], ["r1"])
        self.assertEqual(merged["not_found"], ["r2"])
        self.assertEqual(merged["failed"], {"r2": "слово не найдено"})
        self.assertEqual(merged["left_to_human"], [{"id": "r2", "why": "не понят"}])
        self.assertEqual(merged["closed_via"], {"r1": "free"})
        self.assertEqual(merged["counts"], {"relabel": 1, "replace": 3, "insert": 3})
        self.assertEqual([c["id"] for c in merged["cards"]], ["r1", "r2"])

    def test_changed_answer_replaces_previous_then_revert(self):
        """К-В3, было: новый ответ ждал отмены прежнего (pending_new). Стало: «Применить» снимает прежний по
        снимку и вносит новый; отмена снимает уже новый."""
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("одно", 0.0))], [item("r1", 0.0, 0.0, "Анна", "одно")])
        DB.set_pack(c.json, {"version": "v1", "items": [
            {"id": "r1", "t1": 0.0, "t2": 0.0,
             "options": [{"label": "Борис", "decision": {"speaker": "Борис"}},
                         {"label": "другое", "decision": {"text": "другое"}}]}]}, {"r1": {
            "id": "r1", "kind": "option", "option": 0, "source": "test", "actor_kind": "human",
            "ts": "2026-01-01"}})

        def apply():
            with patch.object(core, "job_json", return_value=(c.json, c.md)):
                return core.apply_answers("demo")

        self.assertEqual(apply()["review"]["applied"], 1)
        self.assertEqual([s["speaker"] for s in T.load(c.json)["segments"]], ["Борис"])
        store = P.answers_state(c.json)
        store["answers"]["r1"].update(option=1, ts="2026-01-02")
        P._write_answers(c.json, store)
        # Новый ответ заменяет применённый одним «Применить»: прежний (говорящий) снят, новый (слово) внесён.
        result = apply()
        self.assertEqual(result["pending_new"], [])
        self.assertEqual(result["replaced"], ["r1"])
        self.assertEqual(result["reverted"], [])
        self.assertEqual(result["voice_profile_warning"]["answer_ids"], ["r1"])
        after = T.load(c.json)
        self.assertEqual([s["speaker"] for s in after["segments"]], ["Анна"])
        self.assertEqual([w["w"] for s in after["segments"] for w in s["words"]], ["другое"])
        # Отмена — уже нового ответа: место как до обоих ответов.
        store = P.answers_state(c.json)
        store["answers"]["r1"] = dict(store["answers"]["r1"], kind="revert", ts="2026-01-03")
        store["answers"]["r1"].pop("option", None)
        P._write_answers(c.json, store)
        result = apply()
        self.assertEqual(result["reverted"], ["r1"])
        after = T.load(c.json)
        self.assertEqual([s["speaker"] for s in after["segments"]], ["Анна"])
        self.assertEqual([w["w"] for s in after["segments"] for w in s["words"]], ["одно"])

    def test_changed_free_answer_replaces_previous(self):
        """К-В3, было: свой текст поверх применённого ждал (pending_new). Стало: заменяет его."""
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("одно", 0.0))], [item("r1", 0.0, 0.0, "Анна", "одно")])
        before = T.load(c.json)
        DB.set_pack(c.json, {"version": "v1", "items": [dict(x) for x in before["review"]]}, {"r1": {
            "id": "r1", "kind": "free", "text": "первое", "source": "test", "actor_kind": "human",
            "ts": "2026-01-01"}})

        def apply():
            with patch.object(core, "job_json", return_value=(c.json, c.md)):
                return core.apply_answers("demo")

        self.assertEqual(apply()["free_text"]["successful_ids"], ["r1"])
        store = P.answers_state(c.json)
        store["answers"]["r1"].update(text="второе", ts="2026-01-02")
        P._write_answers(c.json, store)
        result = apply()
        self.assertEqual(result["pending_new"], [])
        self.assertEqual(result["replaced"], ["r1"])
        self.assertEqual(result["free_text"]["successful_ids"], ["r1"])
        self.assertNotIn("r1", result["human"])
        self.assertEqual(result["reverted"], [])
        after = T.load(c.json)
        self.assertEqual([w["w"] for s in after["segments"] for w in s["words"]], ["второе"])
        self.assertNotEqual(after["review"][0]["status"], "human")
        self.assertEqual(P.answers_state(c.json)["answers"]["r1"]["text"], "второе")

    def test_undo_removes_vocabulary_suggestion_of_answer(self):
        c = Case([seg("Борис", W("это Kwartzline", 0.0))], [item("r1", 0.3, 0.3, "Борис", "Kwartzline")])
        before = T.load(c.json)
        T.apply_review(c.json, c.md, [{"id": "r1", "text": "Quartzline"}], by="human")
        after = T.load(c.json)
        self.assertTrue(any(v.get("card") == "r1" for v in after.get("vocab_suggestions") or []))
        T.undo_answer(c.json, c.md, "r1", T.answer_snapshot(before, after))
        restored = T.load(c.json)
        self.assertEqual(restored["segments"], before["segments"])
        self.assertFalse(any(v.get("to") == "Quartzline" for v in restored.get("vocab_suggestions") or []))

    def test_text_speaker_and_order_have_separate_provenance(self):
        c = Case([seg("Анна", W("одно два три", 0.0))],
                 [item("r1", 0.0, 0.0, "Анна", "одно"), item("r2", 0.3, 0.3, "Анна", "два"),
                  item("r3", 0.6, 0.6, "Анна", "три")])
        data, _ = T.apply_word_edits(c.json, c.md, [
            {"op": "replace", "t": 0.0, "w": "одно", "text": "первое", "card": "r1"},
            {"op": "relabel", "t": 0.3, "w": "два", "speaker": "Борис", "card": "r2"},
            {"op": "overlap_move", "t": 0.6, "w": "три", "after_t": 0.0, "card": "r3"}], by="human")
        words = {w["w"]: w for s in data["segments"] for w in s["words"]}
        self.assertEqual(set(words["первое"]["provenance"]), {"text"})
        self.assertEqual(set(words["два"]["provenance"]), {"speaker"})
        self.assertEqual(set(words["три"]["provenance"]), {"order"})
        self.assertEqual((words["три"]["s"], words["три"]["e"]), (0.6, 0.85))

    def test_model_cannot_override_human_text_or_speaker(self):
        c = Case([seg("Анна", W("одно", 0.0))], [item("r1", 0.0, 0.0, "Анна", "одно")])
        T.apply_review(c.json, c.md, [{"id": "r1", "speaker": "Борис"}], by="human")
        before = T.load(c.json)
        data, report = T.apply_review(c.json, c.md, [{"id": "r1", "speaker": "Анна", "text": "другое"}],
                                      by="claude")
        self.assertTrue(report.get("conflicts"))
        self.assertEqual(data["segments"], before["segments"])

    def test_word_edit_does_not_fall_back_to_different_word_at_same_time(self):
        c = Case([seg("Анна", W("одно", 0.0))], [item("r1", 0.0, 0.0, "Анна", "одно")])
        data, rep = T.apply_word_edits(c.json, c.md,
            [{"op": "replace", "t": 0.0, "w": "исчезло", "text": "другое", "card": "r1"}], by="human")
        self.assertIn("r1", rep["failed"])
        self.assertEqual(data["segments"][0]["text"], "одно")

    def test_snapshot_keeps_only_changed_segments(self):
        segments = [seg("Анна", W(f"слово{i}", float(i * 2))) for i in range(200)]
        c = Case(segments, [item("r1", 200.0, 200.0, "Анна", "слово100")])
        before = T.load(c.json)
        after, _ = T.apply_review(c.json, c.md, [{"id": "r1", "text": "другое"}], by="human")
        snapshot = T.answer_snapshot(before, after)
        self.assertEqual(snapshot["format"], 3)          # К-В4: было 2
        self.assertEqual(len(snapshot["segment_patches"]), 1)
        self.assertLess(len(json.dumps(snapshot, ensure_ascii=False)),
                        len(json.dumps(before["segments"], ensure_ascii=False)) // 4)
        result = T.undo_answer(c.json, c.md, "r1", snapshot)
        self.assertTrue(result.get("reverted"))
        self.assertEqual(T.load(c.json)["segments"], before["segments"])

    def test_legacy_full_snapshot_still_restores(self):
        c = Case([seg("Анна", W("одно два", 0.0))], [item("r1", 0.0, 0.0, "Анна", "одно")])
        before = T.load(c.json)
        after, _ = T.apply_review(c.json, c.md, [{"id": "r1", "text": "другое"}], by="human")
        old = {"segments": before["segments"], "review": before["review"],
               "edits_before": len(before["edits"]), "after": T._undo_fingerprint(after)}
        self.assertTrue(T.undo_answer(c.json, c.md, "r1", old).get("reverted"))
        self.assertEqual(T.load(c.json)["segments"], before["segments"])

    def test_damaged_compact_snapshot_is_not_applied(self):
        c = Case([seg("Анна", W("одно", 0.0))], [item("r1", 0.0, 0.0, "Анна", "одно")])
        before = T.load(c.json)
        after, _ = T.apply_review(c.json, c.md, [{"id": "r1", "text": "другое"}], by="human")
        snapshot = T.answer_snapshot(before, after)
        snapshot["segment_patches"][0]["after"] = "x"     # К-В4: место ищется по участку «после», не по номеру
        self.assertIn("conflict", T.undo_answer(c.json, c.md, "r1", snapshot))
        self.assertEqual(T.load(c.json), after)

    def test_batch_options_can_be_undone_in_reverse_order(self):
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("одно два", 0.0))],
                 [item("r1", 0.0, 0.0, "Анна", "одно"), item("r2", 0.3, 0.3, "Анна", "два")])
        before = T.load(c.json)
        entries = [dict(r, options=[{"label": "исправить", "decision": {"text": new}}])
                   for r, new in zip(before["review"], ["первое", "второе"])]
        DB.set_pack(c.json, {"version": "v1", "items": entries}, {
            rid: {"id": rid, "kind": "option", "option": 0, "source": "test", "actor_kind": "human",
                  "ts": "2026-01-01"}
            for rid in ("r1", "r2")})
        with patch.object(core, "job_json", return_value=(c.json, c.md)):
            self.assertEqual(core.apply_answers("demo")["applied_from_answers"], 2)
            for rid in ("r1", "r2"):
                store = P.answers_state(c.json)
                store["answers"][rid].update(kind="revert", ts="2026-01-02")
                P._write_answers(c.json, store)
                self.assertEqual(core.apply_answers("demo")["reverted"], [rid])
        after = T.load(c.json)
        self.assertEqual(after["segments"], before["segments"])
        self.assertTrue(all(i["status"] == "open" for i in after["review"]))

    def test_new_pack_records_target_ids(self):
        from unittest.mock import patch
        import review_pack as P
        c = Case([seg("Анна", W("первое", 0.0)), seg("Борис", W("второе", 0.0))],
                 [item("r1", 0.0, 0.0, "Борис", "второе")])
        data = T.load(c.json)
        source = c.d / "demo.wav"
        source.write_bytes(b"")
        data["file"] = str(source)
        DB.put(c.json, data)
        with patch.object(P, "cut_clip", return_value=0.0):
            P.build(c.json, [{"id": "r1", "options": [{"label": "да", "decision": {}}]}])
        manifest = P.manifest(c.json)
        self.assertEqual(manifest["recording_id"], data["recording_id"])
        self.assertEqual(manifest["source_revision"], data["source_revision"])
        self.assertEqual(manifest["items"][0]["word_ids"], [data["segments"][1]["words"][0]["word_id"]])

    def test_word_ids_prevent_retargeting_same_time(self):
        c = Case([seg("Анна", W("первое", 0.0)), seg("Борис", W("второе", 0.0))],
                 [item("r1", 0.0, 0.0, "Борис", "второе")])
        data = T.load(c.json)
        self.assertEqual(T._find_span(data, data["review"][0])[0], 1)
        target = data["segments"][1]["words"][0]["word_id"]
        data["segments"].pop(1)
        DB.put(c.json, data)
        data, report = T.apply_review(c.json, c.md, [{"id": "r1", "word_ids": [target], "text": "иное"}], by="human")
        self.assertEqual(report["not_found"], ["r1"])
        self.assertEqual(data["segments"][0]["text"], "первое")
        self.assertEqual(data["review"][0]["status"], "open")

    def test_pack_rejects_another_recording(self):
        c, P, apply = self._answer_case()
        man = P.manifest(c.json)
        man["recording_id"] = "other-recording"
        DB.set_manifest(c.json, man)
        before = T.load(c.json)
        self.assertIn("source_conflict", apply())
        self.assertEqual(body(T.load(c.json)), body(before))

    def _answer_case(self):
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("одно два", 0.0))], [item("r1", 0.0, 0.0, "Анна", "одно")])
        DB.set_pack(c.json, {"version": "v1", "items": [{"id": "r1", "t1": 0.0, "t2": 0.0,
                 "options": [{"label": "сменить", "decision": {"speaker": "Борис"}}]}]}, {"r1": {"id": "r1", "kind": "option",
                 "option": 0, "source": "test", "actor_kind": "human", "ts": "2026-01-01"}})
        def apply():
            with patch.object(core, "job_json", return_value=(c.json, c.md)):
                return core.apply_answers("demo")
        return c, P, apply

    def test_structural_undo_restores_speaker_and_provenance(self):
        import voices
        c, P, apply = self._answer_case()
        before = T.load(c.json)
        first = apply()
        self.assertEqual(first["review"]["applied"], 1)
        self.assertNotIn("voice_profile_warning", first)
        self.assertEqual(apply()["unchanged"], ["r1"])
        store = P.answers_state(c.json)
        store["answers"]["r1"].update(kind="revert", ts="2026-01-02")
        P._write_answers(c.json, store)
        result = apply()
        self.assertEqual(result["reverted"], ["r1"])
        self.assertEqual(result["voice_profile_warning"]["answer_ids"], ["r1"])
        self.assertIn("мог остаться", result["voice_profile_warning"]["message"])
        after = T.load(c.json)
        self.assertEqual(after["segments"], before["segments"])
        self.assertEqual(after["review"][0]["status"], "open")
        self.assertFalse(voices._human_pairs(after))
        self.assertFalse(any(w.get("by") == "human" for s in after["segments"] for w in s["words"]))

    def test_undo_conflicts_after_later_edit(self):
        c, P, apply = self._answer_case()
        apply()
        T.edit_span(c.json, c.md, 0.3, 0.3, "новое", by="human")
        later = T.load(c.json)
        store = P.answers_state(c.json)
        store["answers"]["r1"].update(kind="revert", ts="2026-01-02")
        P._write_answers(c.json, store)
        result = apply()
        self.assertTrue(result["undo_conflicts"])
        self.assertNotIn("voice_profile_warning", result)
        self.assertEqual(body(T.load(c.json)), body(later))

    def test_changed_answer_after_later_edit_is_refused(self):
        """К-В3, было: новый ответ ждал отмены, отмену не запускал. Стало: «Применить» пробует снять прежний;
        после него стенограмма менялась — отказ словами, прежний ответ и поздняя правка на месте."""
        c, P, apply = self._answer_case()
        apply()
        T.edit_span(c.json, c.md, 0.3, 0.3, "новое", by="human")
        later = T.load(c.json)
        man = P.manifest(c.json)
        man["items"][0]["options"].append({"label": "другой", "decision": {"speaker": "Вера"}})
        DB.set_manifest(c.json, man)
        store = P.answers_state(c.json)
        store["answers"]["r1"].update(option=1, ts="2026-01-02")
        P._write_answers(c.json, store)
        result = apply()
        self.assertEqual(result["replaced"], [])
        self.assertEqual([row["id"] for row in result["undo_conflicts"]], ["r1"])
        row = next(r for r in result["outcomes"] if r["id"] == "r1")
        self.assertEqual(row["outcome"], "undo_conflict")
        self.assertIn("прежний ответ не заменён", row["detail"])
        self.assertIn("«исправь место карточки 1»", row["detail"])
        self.assertNotIn("voice_profile_warning", result)
        self.assertEqual(body(T.load(c.json)), body(later))
        self.assertEqual(P.answer_states(c.json)["r1"]["state"], "undo_conflict")
        # новый ответ не потерян: он сохранён и ждёт; «Вернуть как было» вернёт внесённый
        self.assertEqual(P.answers_state(c.json)["answers"]["r1"]["option"], 1)

    def test_was_now_shows_word_inserted_after_place(self):
        """М-2: одно слово заменено двумя — второе стоит после конца прежнего, вне окна места. Было: «было → стало»
        без него («восьмое → восьмое»); стало: «стало» со вставленным словом — и в предпросмотре, и при записи."""
        import review_pack as P
        for text, now in (("восьмое слово", "Анна: восьмое слово"), ("восьмое слово ещё", "Анна: восьмое слово ещё"),
                          ("седьмое восьмое", "Анна: седьмое восьмое")):
            with self.subTest(text=text):
                c = Case([seg("Анна", W("пятое шестое восьмое девятое", 0.0))],
                         [item("r1", 0.6, 0.6, "Анна", "восьмое")])
                DB.set_pack(c.json, {"version": "v1", "items": [dict(T.load(c.json)["review"][0],
                                                                                 options=[])]})
                preview = P.apply_free(c.json, c.md, {"r1": {"text": text}}, dry_run=True)
                self.assertEqual(preview["cards"][0]["was_now"], "Анна: восьмое → " + now)
                applied = P.apply_free(c.json, c.md, {"r1": {"text": text}})
                self.assertEqual(applied["cards"][0]["was_now"], "Анна: восьмое → " + now)
                self.assertEqual(T.load(c.json)["edits"][-1]["after"]["text"], now)

    def test_free_preview_does_not_write(self):
        import review_pack as P
        c = Case([seg("Анна", W("и он", 0.0)), seg("Борис", W("Ну,", 0.55)),
                  seg("Анна", W("у нас", 0.9))], [item("r1", 0.0, 1.2, "Анна", "и он Ну, у нас")])
        DB.set_pack(c.json, {"version": "v1", "items": [dict(T.load(c.json)["review"][0], options=[])]})
        before_json, before_md = c.json.read_bytes(), c.md.read_bytes()
        state_before = P.answers_state(c.json)
        doc_before = T.load(c.json)                                   # запись в базе, со счётчиками версий
        result = P.apply_free(c.json, c.md, {"r1": {"text": "Анна: и он у нас"}}, dry_run=True)
        self.assertEqual(result["successful_ids"], ["r1"])
        self.assertTrue(result["cards"][0]["was_now"])
        self.assertEqual(c.json.read_bytes(), before_json)
        self.assertEqual(c.md.read_bytes(), before_md)
        self.assertEqual(P.answers_state(c.json), state_before)       # предпросмотр ничего не сохраняет:
        self.assertEqual(T.load(c.json), doc_before)                  # ни содержимое записи, ни ревизии в базе

    def _overlap_free_case(self, with_ids=True):
        import review_pack as P
        c = Case([seg("Анна", W("слово", 0.0)), seg("Борис", W("слово", 0.0))],
                 [item("r1", 0.0, 0.0, "Анна", "слово"), item("r2", 0.0, 0.0, "Борис", "слово")])
        data = T.load(c.json)
        items = []
        for n, review in enumerate(data["review"]):
            it = dict(review, options=[])
            if with_ids:
                it["word_ids"] = [data["segments"][n]["words"][0]["word_id"]]
            items.append(it)
        DB.set_pack(c.json, {"version": "v1", "recording_id": data["recording_id"], "items": items})
        return c, P, data

    def test_free_id_targets_only_overlapping_word_and_undo(self):
        from unittest.mock import patch
        import core
        c, P, original = self._overlap_free_case()
        answers = {"r2": {"id": "r2", "version": "v1", "kind": "free",
                          "text": "новое", "source": "local", "actor_kind": "human", "ts": "2026-01-01"}}
        DB.set_pack(c.json, P.manifest(c.json), answers)
        preview = P.apply_free(c.json, c.md, answers, dry_run=True)
        self.assertEqual(preview["successful_ids"], ["r2"])
        self.assertEqual(body(T.load(c.json)), body(original))
        with patch.object(core, "job_json", return_value=(c.json, c.md)):
            result = core.apply_answers("demo")
            self.assertEqual(result["free_text"]["successful_ids"], ["r2"])
            changed = T.load(c.json)
            self.assertEqual([s["text"] for s in changed["segments"]], ["слово", "новое"])
            store = P.answers_state(c.json)
            store["answers"]["r2"].update(kind="revert", ts="2026-01-02")
            P._write_answers(c.json, store)
            self.assertEqual(core.apply_answers("demo")["reverted"], ["r2"])
        self.assertEqual(T.load(c.json)["segments"], original["segments"])

    def test_legacy_free_overlap_requires_person(self):
        c, P, original = self._overlap_free_case(with_ids=False)
        result = P.apply_free(c.json, c.md, {"r2": {"text": "новое"}})
        self.assertEqual(result["successful_ids"], [])
        self.assertTrue(result["left_to_human"])
        self.assertEqual(T.load(c.json)["segments"], original["segments"])

    def test_both_simultaneous_ids_can_be_edited_independently(self):
        c, P, _ = self._overlap_free_case()
        result = P.apply_free(c.json, c.md, {"r1": {"text": "первое"}, "r2": {"text": "второе"}})
        self.assertEqual(set(result["successful_ids"]), {"r1", "r2"})
        self.assertEqual([s["text"] for s in T.load(c.json)["segments"]], ["первое", "второе"])

    def test_conflicting_free_answers_are_preflighted_before_any_application(self):
        """Противоречивые ответы на один word_id нужно обнаружить до первой записи."""
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("слово", 0.0))],
                 [item("r1", 0.0, 0.0, "Анна", "слово"), item("r2", 0.0, 0.0, "Анна", "слово")])
        before = T.load(c.json)
        wid = before["segments"][0]["words"][0]["word_id"]
        DB.set_pack(c.json, {"version": "v1", "recording_id": before["recording_id"],
                 "items": [dict(r, options=[], word_ids=[wid]) for r in before["review"]]}, {
            rid: {"id": rid, "version": "v1", "kind": "free", "text": text,
                  "source": "local", "actor_kind": "human", "ts": "2026-01-01"}
            for rid, text in (("r1", "первое"), ("r2", "второе"))})
        with patch.object(core, "job_json", return_value=(c.json, c.md)):
            result = core.apply_answers("demo")
        self.assertTrue(result["free_text"]["conflicts"])
        self.assertEqual(T.load(c.json)["segments"], before["segments"])

    def test_free_option_conflict_blocks_both_but_independent_answer_applies(self):
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("альфа бета", 0.0))],
                 [item("r1", 0.0, 0.0, "Анна", "альфа"), item("r2", 0.0, 0.0, "Анна", "альфа"),
                  item("r3", 0.3, 0.3, "Анна", "бета")])
        before = T.load(c.json)
        words = before["segments"][0]["words"]
        items = [dict(r, word_ids=[words[0 if n < 2 else 1]["word_id"]],
                      diagnostic_id=f"diag-{r['id']}",
                      options=[{"label": "изменить", "decision": {"text": "другое"}}])
                 for n, r in enumerate(before["review"])]
        DB.set_pack(c.json, {"version": "v1", "recording_id": before["recording_id"], "items": items}, {
            "r1": {"id": "r1", "kind": "free", "text": "первое", "source": "local", "actor_kind": "human",
                   "ts": "2026-01-01"},
            "r2": {"id": "r2", "kind": "option", "option": 0, "source": "local", "actor_kind": "human",
                   "ts": "2026-01-01"},
            "r3": {"id": "r3", "kind": "free", "text": "третье", "source": "local", "actor_kind": "human",
                   "ts": "2026-01-01"}})
        with patch.object(core, "job_json", return_value=(c.json, c.md)):
            result = core.apply_answers("demo")
        self.assertEqual(result["preflight_conflicts"][0]["cards"], ["r1", "r2"])
        self.assertEqual(result["free_text"]["successful_ids"], ["r3"])
        self.assertEqual(T.load(c.json)["segments"][0]["text"], "альфа третье")
        store = P.answers_state(c.json)
        self.assertEqual(set(store["applied_answers"]), {"r3"})
        audit = {event["id"]: event for event in store["application_events"]}
        self.assertEqual({aid: audit[aid]["outcome"] for aid in ("r1", "r2", "r3")},
                         {"r1": "blocked_preflight", "r2": "blocked_preflight", "r3": "applied"})
        self.assertEqual(audit["r1"]["diagnostic_id"], "diag-r1")

    def test_conflict_preflight_is_read_only(self):
        import review_pack as P
        c, P, before = self._overlap_free_case()
        # Одна и та же цель, даже если результаты ещё не записаны.
        man = P.manifest(c.json)
        man["items"][1]["word_ids"] = man["items"][0]["word_ids"]
        DB.set_manifest(c.json, man)
        before_json, before_md = c.json.read_bytes(), c.md.read_bytes()
        result = P.preflight_answers(c.json, c.md, [], {"r1": {"text": "первое"}, "r2": {"text": "второе"}})
        self.assertEqual(result[0]["cards"], ["r1", "r2"])
        self.assertEqual(c.json.read_bytes(), before_json)
        self.assertEqual(c.md.read_bytes(), before_md)

    def test_changed_answer_and_overlapping_free_keep_previous(self):
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("альфа", 0.0))],
                 [item("r1", 0.0, 0.0, "Анна", "альфа"), item("r2", 0.0, 0.0, "Анна", "альфа")])
        data = T.load(c.json)
        wid = data["segments"][0]["words"][0]["word_id"]
        opts = [{"label": "первое", "decision": {"text": "первое"}},
                {"label": "второе", "decision": {"text": "второе"}}]
        DB.set_pack(c.json, {"version": "v1", "recording_id": data["recording_id"],
                 "items": [dict(r, word_ids=[wid], options=opts) for r in data["review"]]}, {"r1": {
            "id": "r1", "kind": "option", "option": 0, "source": "local", "actor_kind": "human",
            "ts": "2026-01-01"}})
        with patch.object(core, "job_json", return_value=(c.json, c.md)):
            self.assertEqual(core.apply_answers("demo")["review"]["successful_ids"], ["r1"])
            previous = T.load(c.json)
            store = P.answers_state(c.json)
            store["answers"]["r1"].update(option=1, ts="2026-01-02")
            store["answers"]["r2"] = {"id": "r2", "kind": "free", "text": "третье",
                                      "source": "local", "actor_kind": "human", "ts": "2026-01-02"}
            P._write_answers(c.json, store)
            result = core.apply_answers("demo")
        outcomes = {row["id"]: row["outcome"] for row in result["outcomes"]}
        # К-В3, было: r1 pending_new. Стало: замена r1 пересекается со своим текстом r2 — обе не вносятся, прежний
        # ответ r1 не снимается
        self.assertEqual(outcomes["r1"], "blocked_preflight")
        self.assertEqual(result["replaced"], [])
        self.assertNotEqual(outcomes["r2"], "applied")
        self.assertEqual(T.load(c.json)["segments"], previous["segments"])
        self.assertEqual(P.answers_state(c.json)["applied_answers"]["r1"], ["option", 0, None])

    def test_free_duplicate_id_is_rejected_without_retargeting(self):
        c, P, original = self._overlap_free_case()
        altered = T.load(c.json)
        altered["segments"][0]["words"][0]["word_id"] = altered["segments"][1]["words"][0]["word_id"]
        # В базе одинаковые ID слов невозможны: сохранение даёт дубликатам новые ID. Защита нужна для документа,
        # прочитанного с повторами (повреждённый файл рядом с аудио), поэтому он подставляется при чтении.
        before = (T.load(c.json), P.answers_state(c.json), c.json.read_bytes(), c.md.read_bytes())
        with mock.patch.object(T, "load", return_value=altered):
            result = P.apply_free(c.json, c.md, {"r2": {"text": "новое"}}, dry_run=True)
        self.assertEqual(result["successful_ids"], [])
        self.assertTrue(result["left_to_human"])
        self.assertEqual((T.load(c.json), P.answers_state(c.json), c.json.read_bytes(), c.md.read_bytes()), before)

    def test_moved_target_does_not_apply_to_old_time(self):
        c, P, original = self._overlap_free_case()
        altered = T.load(c.json)
        altered["segments"][1]["words"][0].update(s=10.0, e=10.2)
        altered["segments"][1].update(start=10.0, end=10.2)
        DB.put(c.json, altered)
        result = P.apply_free(c.json, c.md, {"r2": {"text": "новое"}}, dry_run=True)
        self.assertEqual(result["successful_ids"], [])
        self.assertTrue(result["left_to_human"])
        self.assertEqual(body(T.load(c.json)), body(altered))

    def test_insert_anchor_uses_id_not_shared_time(self):
        c, _, original = self._overlap_free_case()
        anchor = original["segments"][1]["words"][0]["word_id"]
        edits = [{"op": "insert", "card": "r2", "s": 0.1, "e": 0.15, "text": "новое",
                  "speaker": "Борис", "after_t": 0.0, "after_id": anchor}]
        out, result = T.apply_word_edits(c.json, c.md, edits)
        self.assertFalse(result["failed"])
        self.assertEqual([(s["speaker"], s["text"]) for s in out["segments"]],
                         [("Анна", "слово"), ("Борис", "слово новое")])

    def test_ambiguous_legacy_anchor_does_not_insert(self):
        c, _, original = self._overlap_free_case()
        edits = [{"op": "insert", "card": "r2", "s": 0.1, "e": 0.15, "text": "новое",
                  "speaker": "Борис", "after_t": 0.0}]
        out, result = T.apply_word_edits(c.json, c.md, edits)
        self.assertIn("r2", result["failed"])
        self.assertEqual(out["segments"], original["segments"])

    def test_delete_targets_id_when_words_share_time(self):
        c, _, original = self._overlap_free_case()
        target = original["segments"][1]["words"][0]["word_id"]
        out, report = T.apply_word_edits(c.json, c.md,
            [{"op": "delete", "card": "r2", "t": 0.0, "w": "слово", "word_id": target}])
        self.assertFalse(report["failed"])
        self.assertEqual([(s["speaker"], s["text"]) for s in out["segments"]], [("Анна", "слово")])

    def test_removed_anchor_blocks_whole_card(self):
        c, _, original = self._overlap_free_case()
        target = original["segments"][1]["words"][0]["word_id"]
        out, report = T.apply_word_edits(c.json, c.md, [
            {"op": "delete", "card": "r2", "t": 0.0, "w": "слово", "word_id": target},
            {"op": "insert", "card": "r2", "s": 0.1, "text": "новое", "speaker": "Борис",
             "after_t": 0.0, "after_id": target}])
        self.assertIn("r2", report["failed"])
        self.assertEqual(out["segments"], original["segments"])

    def test_free_answer_undo_preserves_structural_order_and_audio_times(self):
        from unittest.mock import patch
        import core
        import review_pack as P
        c = Case([seg("Анна", W("и он", 0.0)), seg("Борис", W("Ну,", 0.55)),
                  seg("Анна", W("у нас", 0.9))], [item("r1", 0.0, 1.2, "Анна", "и он Ну, у нас")])
        before = T.load(c.json)
        DB.set_pack(c.json, {"version": "v1", "items": [dict(before["review"][0], options=[])]}, {"r1": {"id": "r1", "kind": "free",
                 "text": "Анна: и он у нас", "source": "test", "actor_kind": "human",
                 "ts": "2026-01-01"}})
        with patch.object(core, "job_json", return_value=(c.json, c.md)):
            result = core.apply_answers("demo")
            self.assertEqual(result["free_text"]["successful_ids"], ["r1"])
            store = P.answers_state(c.json)
            store["answers"]["r1"].update(kind="revert", ts="2026-01-02")
            P._write_answers(c.json, store)
            self.assertEqual(core.apply_answers("demo")["reverted"], ["r1"])
        after = T.load(c.json)
        self.assertEqual(after["segments"], before["segments"])
        self.assertNotIn("Анна:", " ".join(w["w"] for s in after["segments"] for w in s["words"]))

    def test_word_identity_and_revision_survive_simple_edit(self):
        c = Case([seg("Анна", W("одно два", 0.0))], [item("r1", 0.0, 0.0, "Анна", "одно")])
        before = T.load(c.json)
        first = before["segments"][0]["words"][0]["word_id"]
        second = before["segments"][0]["words"][1]["word_id"]
        T.apply_review(c.json, c.md, [{"id": "r1", "text": "другое"}], by="human")
        after = T.load(c.json)
        self.assertEqual(after["recording_id"], before["recording_id"])
        self.assertEqual(after["source_revision"], before["source_revision"] + 1)
        self.assertEqual([w["word_id"] for w in after["segments"][0]["words"]], [first, second])

    def test_missing_target_is_not_successful(self):
        c = Case([seg("Анна", W("одно", 0.0))], [item("r1", 9.0, 9.0, "Анна", "нет")])
        data, report = T.apply_review(c.json, c.md, [{"id": "r1", "text": "другое"}], by="human")
        self.assertEqual(report["not_found"], ["r1"])
        self.assertNotIn("r1", report["successful_ids"])
        self.assertEqual(data["review"][0]["status"], "open")

    def test_conflicting_review_does_not_change_or_close_card(self):
        words = W("одно", 0.0)
        words[0].update(edited="r0", by="human")
        c = Case([seg("Анна", words)], [item("r1", 0.0, 0.0, "Анна", "одно")])
        data, report = T.apply_review(c.json, c.md, [{"id": "r1", "text": "другое"}], by="human")
        self.assertEqual(data["segments"][0]["text"], "одно")
        self.assertEqual(data["review"][0]["status"], "open")
        self.assertNotIn("r1", report["successful_ids"])
        self.assertEqual(report["conflicts"][0]["id"], "r1")

    def test_explicit_empty_applied_map_is_not_legacy(self):
        import review_pack as P
        store = {"applied_at": "2026-11-12", "applied_answers": {},
                 "answers": {"r1": {"kind": "revert", "actor_kind": "human", "ts": "2026-11-11"}}}
        self.assertEqual(P._applied_map(store), {})


class ReviewList(unittest.TestCase):
    def test_filters_and_brief(self):
        rv = [item("r1", 0.0, 0.2, "Борис", "а" * 300, ("voice",)), item("r2", 1.0, 3.0, "Анна", "б", ("asr", "conf")),
              {**item("r3", 4.0, 4.5, "Анна", "в", ("asr",)), "status": "resolved"}]
        c = Case([seg("Борис", W("а", 0.0)), seg("Анна", W("б в г д е ж", 1.0, step=0.6))], rv)
        r = T.review_list(c.json, brief=True)
        self.assertEqual(r["total"], 2)
        self.assertEqual(r["by_reason"], {"voice": 1, "asr": 1, "conf": 1})
        self.assertNotIn("reply", r["items"][0])
        self.assertLessEqual(len(r["items"][0]["text"]), 120)
        self.assertEqual([i["id"] for i in T.review_list(c.json, reasons=["asr"])["items"]], ["r2"])
        self.assertEqual([i["id"] for i in T.review_list(c.json, min_sec=1.0)["items"]], ["r2"])
        self.assertEqual([i["id"] for i in T.review_list(c.json, status="all", brief=True)["items"]], ["r1", "r2", "r3"])
        self.assertEqual(T.review_list(c.json, limit=1)["next_offset"], 1)


    def test_priority_mode_filters_then_sorts_all_items_before_pagination(self):
        import core
        import rt
        import server

        review = [item("r1", 0.0, 0.2, "Анна", "слово", ("conf",)),
                  item("r2", 1.0, 1.2, "Анна", "было", ("voice",)),
                  {**item("r3", 2.0, 4.5, "Анна", "", ("missed",)), "status": "resolved"},
                  item("r4", 5.0, 5.2, "Анна", "ещё", ("voice",)),
                  item("r5", 6.0, 8.5, "Анна", "", ("missed",))]
        c = Case([seg("Анна", W("слово было ещё", 0.0))], review)
        with mock.patch.object(core, "_done_json", return_value={"json": str(c.json)}):
            normal = core.review_items("demo", limit=2)
            self.assertEqual([row["id"] for row in normal["items"]], ["r1", "r2"])
            self.assertNotIn("order", normal)
            with mock.patch.object(rt, "out") as print_result:
                rt.main(["review", "demo", "--order", "priority", "--limit", "2"])
            first, = print_result.call_args.args
            self.assertEqual([row["id"] for row in first["items"]], ["r5", "r2"])
            self.assertEqual(first["order"], "priority")
            self.assertEqual(first["total"], 4)
            self.assertEqual(first["by_reason"], normal["by_reason"])
            second = json.loads(server.review_items("demo", offset=first["next_offset"], limit=2,
                                                   brief=True, order="priority"))
            self.assertEqual([row["id"] for row in second["items"]], ["r4", "r1"])
            self.assertNotIn("next_offset", second)
            filtered = core.review_items("demo", reasons="voice", order="priority")
            self.assertEqual([row["id"] for row in filtered["items"]], ["r2", "r4"])

    def test_priority_mode_uses_recording_vocabulary(self):
        import core

        with tempfile.TemporaryDirectory(dir=_TMP) as temp:
            path = Path(temp) / "vocab.json"
            path.write_text(json.dumps({"group": "demo", "terms": ["Лисицын"]}), encoding="utf-8")
            data = {
                "file": str(Path(temp) / "synthetic.wav"), "duration": "00:00:02", "speakers": ["Анна"],
                "segments": [seg("Анна", W("слово лисицын", 0.0))], "group": "demo",
                "quality": {"vocab": str(path)}, "review": [
                    item("r1", 0.0, 0.2, "Анна", "слово", ("voice",)),
                    item("r2", 1.0, 1.2, "Анна", "лисицын", ("overlap",)),
                ],
            }
            jp, _, _ = DB.new_record(None, data, Path(temp))
            with mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
                for brief in (False, True):
                    result = core.review_items("demo", order="priority", brief=brief)
                    self.assertEqual([(row["id"], row["priority"]) for row in result["items"]],
                                     [("r2", "required"), ("r1", "wanted")])
                with self.assertRaisesRegex(core.CoreError, "order"):
                    core.review_items("demo", order="unknown")

    def test_priority_mode_without_matching_vocabulary_keeps_plain_levels(self):
        """T334-5: словарь чужой группы и запись без словаря — термин не поднимается, порядок исходный."""
        import core

        with tempfile.TemporaryDirectory(dir=_TMP) as temp:
            path = Path(temp) / "vocab.json"
            path.write_text(json.dumps({"group": "other", "terms": ["Лисицын"]}), encoding="utf-8")
            for name, quality in (("foreign", {"vocab": str(path)}), ("none", {})):
                with self.subTest(name):
                    data = {
                        "file": str(Path(temp) / f"{name}.wav"), "duration": "00:00:02", "speakers": ["Анна"],
                        "segments": [seg("Анна", W("слово лисицын", 0.0))], "group": "demo",
                        "quality": quality, "review": [
                            item("r1", 0.0, 0.2, "Анна", "слово", ("voice",)),
                            item("r2", 1.0, 1.2, "Анна", "лисицын", ("overlap",)),
                        ],
                    }
                    (Path(temp) / name).mkdir()
                    jp, _, _ = DB.new_record(None, data, Path(temp) / name)
                    with mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
                        result = core.review_items("demo", order="priority", brief=True)
                    self.assertEqual([(row["id"], row["priority"]) for row in result["items"]],
                                     [("r1", "wanted"), ("r2", "optional")])



class SharedVocab(unittest.TestCase):
    def test_transcript_with_shared_vocab_never_feeds_group_profile(self):
        try:
            import numpy  # noqa: F401
            import voices
        except Exception:
            self.skipTest("нет numpy")
        d = Path(tempfile.mkdtemp(dir=_TMP))
        (d / "a.transcript.json").write_text(json.dumps(
            {"file": str(d / "a.mp3"), "no_profile": True, "names_confirmed": True, "group": None,
             "segments": [seg("Анна", W("раз два", 0.0))]}, ensure_ascii=False), encoding="utf-8")

        class Boom:
            def spans(self, *a, **k):
                raise AssertionError("не должно считать отпечатки")
        prof = voices.load_profile(d / "нет.json")
        self.assertFalse(voices.learn(prof, d, Boom(), lambda p: None, group="demo-group"))


if __name__ == "__main__":
    unittest.main()
