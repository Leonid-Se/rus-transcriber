"""PR-3 карточки «Наложение»: нейтральная генерация вида, старый пакет без новых полей,
страница разбора (чипы и действия) и интеграция ответ -> apply на синтетике murco-подобно.

Место r1 с причиной overlap и сохранённой зоной получает карточку с окном зоны: расширенное окно
сегмента (пересечение с зоной ± по соседу), предвыбор (пересечение без дубля), дубль-кандидат и
говорящих вставки. Разметка владельца E0: вставка — 2 слова, перед ней дубль. Только синтетика.
"""
import atexit
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-overlap-card-data-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import core  # noqa: E402
import core_apply  # noqa: E402
import db_record as DB  # noqa: E402
import review_answers  # noqa: E402
import review_pack  # noqa: E402
import transcript  # noqa: E402
import worker  # noqa: E402


def _word(wid, text, start):
    return {"word_id": wid, "w": text, "s": round(start, 2), "e": round(start + 0.3, 2), "c": 0.9}


def fixture(*, with_zone=True, flat_indexes=(3, 4, 5, 6), duplicate=4, inserts=None, asr_problem=False):
    """Анна говорит, внутри зоны — вставка Бориса; w5 «водки.» — дубль перед «Русской водки,»."""
    texts = ["первое", "предложение", "говорит", "становится", "водки.",
             "Русской", "водки,", "а", "потом", "конец"]
    words = [_word(f"w{i + 1}", text, i * 0.35) for i, text in enumerate(texts)]
    seg_a = {"segment_id": "seg-a", "speaker": "Анна", "label": "speaker-1",
             "start": words[0]["s"], "end": words[-1]["e"],
             "text": " ".join(texts), "words": words}
    if inserts:
        seg_a["inserts"] = inserts
    seg_b = {"segment_id": "seg-b", "speaker": "Вера", "label": "speaker-3",
             "start": 5.0, "end": 5.7, "text": "следом реплика",
             "words": [_word("w11", "следом", 5.0), _word("w12", "реплика", 5.4)]}
    zone = {"start": 1.3, "end": 2.3, "tracks": [], "flat_indexes": list(flat_indexes)}
    if duplicate is not None:
        zone["duplicate_flat_index"] = duplicate
    return {"file": "x", "duration": "00:00:10", "speakers": ["Анна", "Борис", "Вера"],
            "speaker_names": {"speaker-1": "Анна", "speaker-2": "Борис", "speaker-3": "Вера"},
            "segments": [seg_a, seg_b],
            "review": [
                {"id": "r1", "status": "open", "text": "Русской", "t": 1.75, "t1": 1.75, "t2": 2.05,
                 "speaker": "Анна", "reasons": ["overlap", "asr"] if asr_problem else ["overlap"],
                 "word_ids": ["w6"],
                 **({"overlap_zone": zone} if with_zone else {}),
                 **({"gap": [1.75, 2.05],
                     "asr_problem": {"model": "whisper", "state": "disagreement",
                                     "words_from": ["primary"]}} if asr_problem else {})},
                {"id": "r2", "status": "open", "text": "потом конец", "t": 2.8, "t1": 2.8, "t2": 3.45,
                 "speaker": "Анна", "reasons": ["voice"], "word_ids": ["w9", "w10"]}],
            "edits": []}


class CardCase(unittest.TestCase):
    def record(self, **kwargs):
        folder = Path(tempfile.mkdtemp(prefix="overlap-card-record-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        jp, md, _rid = DB.new_record(self, fixture(**kwargs), folder)
        return jp, md

    def neutral_pack(self, jp):
        with mock.patch.object(core, "_done_json", return_value={"json": str(jp)}), \
                mock.patch.object(review_pack, "cut_clip", side_effect=lambda _s, t1, _t2, _out: t1):
            core.build_review_pack("demo")
        return {it["id"]: it for it in review_pack.manifest(jp)["items"]}

    @staticmethod
    def flat(data):
        return [w for s in data["segments"] for w in s["words"]]


class GenerationTests(CardCase):
    def test_zone_place_gets_overlap_card_window_preselection_duplicate(self):
        jp, _md = self.record()
        items = self.neutral_pack(jp)
        card = items["r1"]
        self.assertEqual(card["question"],
                         "Здесь вставка другого говорящего? Отметьте слова вставки и прослушайте фрагмент.")
        self.assertEqual(card["answer_mode"], "overlap")
        ov = card["overlap_card"]
        # расширенное окно: пересечение w4–w7 и по соседу внутри сегмента (w3 и w8)
        self.assertEqual([w["word_id"] for w in ov["words"]],
                         ["w3", "w4", "w5", "w6", "w7", "w8"])
        self.assertEqual([w["w"] for w in ov["words"]],
                         ["говорит", "становится", "водки.", "Русской", "водки,", "а"])
        # предвыбор — пересечение с зоной без дубля-кандидата
        self.assertEqual(ov["preselected_word_ids"], ["w4", "w6", "w7"])
        self.assertEqual(ov["duplicate_word_id"], "w5")
        self.assertNotIn("w5", ov["preselected_word_ids"])
        self.assertEqual(ov["segment_speaker"], "Анна")
        # сегмент Веры окно не пересекает; выбор — из остальных говорящих записи
        self.assertEqual(ov["speaker_candidates"], ["Борис", "Вера"])
        self.assertIsNone(ov["speaker"])
        self.assertEqual([o["label"] for o in card["options"]], ["Применить разметку", "Один говорящий"])
        self.assertEqual(card["options"][0]["decision"]["overlap"],
                         {"word_ids": ["w4", "w6", "w7"], "speaker": "Борис", "drop_word_ids": ["w5"]})
        self.assertEqual(card["options"][1]["decision"]["overlap"]["word_ids"], [])
        # место без зоны — прежняя нейтральная карточка
        plain = items["r2"]
        self.assertNotIn("overlap_card", plain)
        self.assertEqual(plain["question"], "Проверьте текст и говорящего. При необходимости введите свой ответ.")
        self.assertEqual([o["label"] for o in plain["options"]], ["Оставить как есть"])

    def test_place_without_zone_gets_plain_card(self):
        jp, _md = self.record(with_zone=False)
        items = self.neutral_pack(jp)
        self.assertNotIn("overlap_card", items["r1"])
        self.assertEqual(items["r1"]["question"],
                         "Проверьте текст и говорящего. При необходимости введите свой ответ.")

    def test_flat_word_missing_from_segments_does_not_break_generation(self):
        """Предвыбор в сборке содержал поддакивание (inserts, в сегментах его нет) и индекс за границей:
        окно строится по сегментам, вставка в чипы не попадает, генерация не падает."""
        # плоский список сборки: w1..w3, «угу» из inserts, дальше w4... — индексы зоны смещены вставкой
        jp_data = fixture(flat_indexes=(3, 4, 5, 6, 99), duplicate=4,
                          inserts=[{"t": 1.0, "speaker": "Борис", "text": "угу"}])
        q = core._overlap_card_question(jp_data, jp_data["review"][0], transcript)
        self.assertIsNotNone(q)
        ov = q["overlap_card"]
        self.assertEqual([w["word_id"] for w in ov["words"]],
                         ["w3", "w4", "w5", "w6", "w7", "w8"])
        self.assertEqual(ov["preselected_word_ids"], ["w4", "w6", "w7"])
        self.assertEqual(ov["duplicate_word_id"], "w5")

    def test_saved_duplicate_before_zone_is_checked_first(self):
        """F4 приёмки №396: сохранённый дубль перед зоной не отбрасывается проверкой пересечения зоны."""
        data = fixture(flat_indexes=(5, 6), duplicate=4)     # w5 «водки.» перед зоной, повтор у w7
        data["review"][0]["overlap_zone"].update({"start": 1.75, "end": 2.3})
        q = core._overlap_card_question(data, data["review"][0], transcript)
        self.assertIsNotNone(q)
        self.assertEqual(q["overlap_card"]["duplicate_word_id"], "w5")

    def test_multiple_zones_preselection_skips_gap_word(self):
        """F1 проверки №411: весь путь worker -> карточка. Worker сохраняет слова, пересекающие любую
        зону, а карточка предвыбирает их же, без слова из промежутка между зонами."""
        data = fixture()
        place = data["review"][0]
        flat = [w for seg in data["segments"] for w in seg["words"]]
        hint = worker._overlap_zone_hint(flat, [(0.1, 0.4), (1.0, 1.3)], [], 0.0, 1.3)
        self.assertEqual(hint["flat_indexes"], [0, 1, 3])     # w1, w2, w4; w3 в промежутке
        place.update({"t1": 0.0, "t2": 1.3, "word_ids": ["w2"], "overlap_zone": hint})
        q = core._overlap_card_question(data, place, transcript)
        self.assertIsNotNone(q)
        self.assertEqual(q["overlap_card"]["preselected_word_ids"], ["w1", "w2", "w4"])

    def test_overlap_card_in_card_fingerprint(self):
        """Смена содержимого окна — другой вопрос: прежний ответ не переносится (_same_question)."""
        jp, _md = self.record()
        items = self.neutral_pack(jp)
        with_ov = items["r1"]
        without = copy.deepcopy(with_ov)
        without.pop("overlap_card")
        without.pop("answer_mode", None)
        self.assertFalse(review_pack._same_question(without, with_ov))
        self.assertTrue(review_pack._same_question(with_ov, copy.deepcopy(with_ov)))
        self.assertNotEqual(review_answers.card_fp(without), review_answers.card_fp(with_ov))

    def test_overlap_card_times_keep_place_t1_for_recuts(self):
        """F1 приёмки: times[0] — t1 места, хотя клип режется от окна зоны; арифметика перерезки
        (t1 − clip_t1) даёт начало отрезка без сдвига."""
        data = fixture()
        place = data["review"][0]
        q = core._overlap_card_question(data, place, transcript)
        item, times = review_pack._card(transcript, data, place, q, None)
        self.assertIsNotNone(item.get("overlap_card"))
        self.assertLess(item["overlap_card"]["words"][0]["s"], place["t1"])
        self.assertEqual(times[0], place["t1"])
        clip_t1 = round(times[0] - times[2], 2)     # как _attach_clip при нарезке от times[2]
        self.assertEqual(round(item["t1"] - clip_t1, 2), round(times[2], 2))


class OldPackTests(CardCase):
    def test_old_pack_without_new_fields_applies_as_before(self):
        jp, md = self.record(with_zone=False)
        questions = [{"id": "r1", "question": "Проверьте текст и говорящего.",
                      "options": [{"label": "Оставить как есть", "decision": {}}]},
                     {"id": "r2", "question": "Проверьте текст и говорящего.",
                      "options": [{"label": "Оставить как есть", "decision": {}}]}]
        with mock.patch.object(review_pack, "cut_clip", side_effect=lambda _s, t1, _t2, _out: t1):
            review_pack.build(jp, questions)
        items = {it["id"]: it for it in review_pack.manifest(jp)["items"]}
        self.assertNotIn("overlap_card", items["r1"])
        before = transcript.load(jp)
        version = review_pack.manifest(jp)["version"]
        DB.answer(jp, "r1", option=0)
        rep = core_apply.apply_answers(jp, md)
        self.assertEqual({r["id"]: r["outcome"] for r in rep["outcomes"] if r["id"] == "r1"},
                         {"r1": "applied"})
        after = transcript.load(jp)
        shape = lambda d: [(s["speaker"], s["text"],
                            [(w["word_id"], w["w"]) for w in s["words"]]) for s in d["segments"]]
        self.assertEqual(shape(after), shape(before))


class IntegrationTests(CardCase):
    def test_owner_marking_answer_to_split_segments(self):
        """Ответ страницы (kind overlap, разметка владельца E0) -> decisions -> apply: 2 слова вставки + дубль."""
        jp, md = self.record()
        items = self.neutral_pack(jp)
        self.assertIn("overlap_card", items["r1"])
        version = review_pack.manifest(jp)["version"]
        answer = {"id": "r1", "version": version, "kind": "overlap",
                  "overlap": {"word_ids": ["w6", "w7"], "speaker": "Борис", "drop_word_ids": ["w5"]}}
        rep = review_pack.add_answers(jp, DB.answers_for(jp, [answer]), "local", trusted_actor="human")
        self.assertFalse(rep["rejected"], rep)
        self.assertEqual(rep["accepted"][0]["answer"],
                         "наложение: вставка — Борис (2 слов), дубль убрать (1)")
        decisions, _drep = review_answers.decisions(jp)
        [dec] = [d for d in decisions if d["id"] == "r1"]
        self.assertEqual(dec["overlap"], {"word_ids": ["w6", "w7"], "speaker": "Борис",
                                          "drop_word_ids": ["w5"]})
        rep = core_apply.apply_answers(jp, md)
        outcomes = {r["id"]: r["outcome"] for r in rep["outcomes"]}
        self.assertEqual(outcomes["r1"], "applied", rep["outcomes"])
        data = transcript.load(jp)
        self.assertEqual([s["speaker"] for s in data["segments"][:3]], ["Анна", "Борис", "Анна"])
        self.assertEqual([s["text"] for s in data["segments"][:3]],
                         ["первое предложение говорит становится", "Русской водки,", "а потом конец"])
        self.assertEqual([w["word_id"] for w in self.flat(data)],
                         ["w1", "w2", "w3", "w4", "w6", "w7", "w8", "w9", "w10", "w11", "w12"])
        place = next(p for p in data["review"] if p["id"] == "r1")
        self.assertEqual(place["status"], "resolved")
        edits = [e for e in data["edits"] if e["id"] == "r1"]
        self.assertEqual(len(edits), 2, edits)
        self.assertEqual(edits[1].get("overlap_drop"), ["w5"])
        # повторное «Применить» ничего не меняет
        core_apply.apply_answers(jp, md)
        self.assertEqual(transcript.load(jp), data)

    def test_one_speaker_answer_via_card_option(self):
        """«Один говорящий» статичным вариантом тоже проходит весь путь и ничего не режет."""
        jp, md = self.record()
        self.neutral_pack(jp)
        version = review_pack.manifest(jp)["version"]
        DB.answer(jp, "r1", option=1)
        before = transcript.load(jp)
        rep = core_apply.apply_answers(jp, md)
        self.assertEqual({r["id"]: r["outcome"] for r in rep["outcomes"] if r["id"] == "r1"},
                         {"r1": "applied"})
        shape = lambda d: [(s["speaker"], s["text"],
                            [(w["word_id"], w["w"]) for w in s["words"]]) for s in d["segments"]]
        self.assertEqual(shape(transcript.load(jp)), shape(before))


class AsrOverlapTests(CardCase):
    """F2 приёмки: место сбоя прохода (asr_problem) с зоной наложения не должно быть тупиковым."""

    OWNER = {"word_ids": ["w6", "w7"], "speaker": "Борис", "drop_word_ids": ["w5"]}

    def shape(self, data):
        return [(s["speaker"], s["text"]) for s in data["segments"]]

    def send(self, jp, **extra):
        version = review_pack.manifest(jp)["version"]
        answer = {"id": "r1", "version": version, "kind": "overlap", "overlap": dict(self.OWNER), **extra}
        rep = review_pack.add_answers(jp, DB.answers_for(jp, [answer]), "local", trusted_actor="human")
        self.assertFalse(rep["rejected"], rep)
        return rep

    def test_asr_card_keeps_overlap_card_and_listened_options(self):
        jp, _md = self.record(asr_problem=True)
        items = self.neutral_pack(jp)
        card = items["r1"]
        self.assertIn("overlap_card", card)
        self.assertEqual(card["answer_mode"], "overlap")
        self.assertIn("listen_fp", card)
        self.assertEqual([o["label"] for o in card["options"]],
                         ["Я прослушал: слова в стенограмме верны", "Я прослушал: здесь тишина"])

    def test_without_listened_refused_as_before(self):
        jp, md = self.record(asr_problem=True)
        self.neutral_pack(jp)
        before = transcript.load(jp)
        self.send(jp, played=True)
        decisions, _ = review_answers.decisions(jp)
        [dec] = [d for d in decisions if d["id"] == "r1"]
        self.assertNotIn("listened", dec)
        _data, rep = transcript.apply_review(jp, md, [dec], by="human")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertIn("подтверждение прослушивания", rep["conflicts"][0]["why"])
        self.assertEqual(self.shape(transcript.load(jp)), self.shape(before))
        place = next(p for p in transcript.load(jp)["review"] if p["id"] == "r1")
        self.assertEqual(place["status"], "open")

    def test_listened_without_played_not_heard(self):
        jp, md = self.record(asr_problem=True)
        self.neutral_pack(jp)
        before = transcript.load(jp)
        self.send(jp, listened="words")
        rep = core_apply.apply_answers(jp, md)
        self.assertEqual({r["id"]: r["outcome"] for r in rep["outcomes"] if r["id"] == "r1"},
                         {"r1": "not_heard"})
        self.assertEqual(self.shape(transcript.load(jp)), self.shape(before))

    def test_listened_and_played_applies_split(self):
        jp, md = self.record(asr_problem=True)
        self.neutral_pack(jp)
        self.send(jp, listened="words", played=True)
        decisions, drep = review_answers.decisions(jp)
        [dec] = [d for d in decisions if d["id"] == "r1"]
        self.assertEqual(dec.get("listened"), "words")
        self.assertEqual(dec.get("overlap"), self.OWNER)
        rep = core_apply.apply_answers(jp, md)
        self.assertEqual({r["id"]: r["outcome"] for r in rep["outcomes"] if r["id"] == "r1"},
                         {"r1": "applied"}, rep["outcomes"])
        data = transcript.load(jp)
        self.assertEqual([s["speaker"] for s in data["segments"][:3]],
                         ["Анна", "Борис", "Анна"])
        self.assertEqual([s["text"] for s in data["segments"][:3]],
                         ["первое предложение говорит становится", "Русской водки,", "а потом конец"])
        place = next(p for p in data["review"] if p["id"] == "r1")
        self.assertEqual(place["status"], "resolved")
        self.assertEqual(place.get("listening", {}).get("result"), "words")


ITEM = {
    "id": "r1", "rev": 1, "t": "00:00:01", "t1": 1.75, "t2": 2.05, "clip": None,
    "speaker": "Анна", "text": "Русской", "reply": "Анна: говорит ⟦Русской⟧",
    "question": "Здесь вставка другого говорящего? Отметьте слова вставки и прослушайте фрагмент.",
    "reasons": ["overlap"], "recommended": None,
    "options": [{"label": "Применить разметку", "decision": {"overlap": {"word_ids": ["w4", "w6", "w7"],
                                                                         "speaker": "Борис",
                                                                         "drop_word_ids": ["w5"]}}},
                {"label": "Один говорящий", "decision": {"overlap": {"word_ids": [], "speaker": "Борис",
                                                                     "drop_word_ids": []}}}],
    "overlap_card": {
        "words": [{"word_id": wid, "w": text, "s": 0.0, "e": 0.3} for wid, text in (
            ("w3", "говорит"), ("w4", "становится"), ("w5", "водки."),
            ("w6", "Русской"), ("w7", "водки,"), ("w8", "а"))],
        "segment_speaker": "Анна",
        "preselected_word_ids": ["w4", "w6", "w7"],
        "duplicate_word_id": "w5",
        "speaker_candidates": ["Борис", "Вера"],
        "speaker": None,
        "zone": {"start": 1.3, "end": 2.3},
    },
}


@unittest.skipUnless(shutil.which("node"), "для проверки JavaScript нужен Node.js")
class PageTests(unittest.TestCase):
    def run_page(self, body, item=None, heard_ids=()):
        from test_place_heard import card_page
        setup = ("const sent = [];\n"
                 "globalThis.render = () => {};\n"
                 "api = {voiceMode: null, async answer(a) { sent.push(a); return {accepted: [{answer: 'ок'}]}; },"
                 " async load() { return {}; }, async event() { return {}; }};\n"
                 "answers = {};\n"
                 "man = {version: 'v1', items: [%s], heard_ids: %s, answer_states: {}, card_conditions: {}, conflicts: []};\n"
                 "const it = man.items[0]; const c = card(it);\n"
                 "const chips = () => c.querySelectorAll('.ov-word');\n"
                 "const btn = (label) => c.querySelectorAll('button').find(b => b.textContent === label);\n"
                 % (json.dumps(item or ITEM, ensure_ascii=False), json.dumps(list(heard_ids))))
        out = card_page(setup + body)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_chips_preselection_duplicate_and_actions(self):
        self.run_page(r'''
const byId = (wid) => chips().find(x => x.dataset.wordId === wid);
if (chips().length !== 6) throw Error("чипов: " + chips().length);
if (chips().map(x => x.textContent).join(" ") !== "говорит становится водки. Русской водки, а")
  throw Error("окно: " + chips().map(x => x.textContent).join(" "));
if (byId("w3").dataset.state !== "main") throw Error("w3 не main: " + byId("w3").dataset.state);
if (byId("w4").dataset.state !== "insert") throw Error("w4 не insert");
if (byId("w5").dataset.state !== "drop") throw Error("w5 не дубль: " + byId("w5").dataset.state);
if (!btn("Применить разметку")) throw Error("нет «Применить разметку»");
if (btn("Применить разметку").disabled) throw Error("применить закрыто при предвыборе");
if (!btn("Один говорящий")) throw Error("нет «Один говорящий»");
if (c.querySelectorAll("button.opt").length) throw Error("обычные варианты не должны показываться");
// разметка владельца: w4 вернуть в основную речь; дубль w5 остаётся отмеченным
byId("w4").onclick();
if (byId("w4").dataset.state !== "main") throw Error("w4 не снята");
btn("Применить разметку").onclick(); await new Promise(r => setTimeout(r, 0));
const a = sent[0] || {};
if (a.kind !== "overlap") throw Error("ответ не overlap: " + JSON.stringify(a));
if (JSON.stringify(a.overlap) !== JSON.stringify({word_ids: ["w6", "w7"], speaker: "Борис",
                                                  drop_word_ids: ["w5"]}))
  throw Error("разметка: " + JSON.stringify(a.overlap));
// «Один говорящий» — пустая разметка
btn("Один говорящий").onclick(); await new Promise(r => setTimeout(r, 0));
if (JSON.stringify((sent[1] || {}).overlap) !== JSON.stringify({word_ids: [], speaker: "Борис",
                                                               drop_word_ids: []}))
  throw Error("один говорящий: " + JSON.stringify(sent[1]));
''')

    def test_apply_disabled_without_marks_and_duplicate_removed_by_click(self):
        self.run_page(r'''
const byId = (wid) => chips().find(x => x.dataset.wordId === wid);
byId("w5").onclick();   // снять дубль
if (byId("w5").dataset.state !== "main") throw Error("дубль не снят кликом: " + byId("w5").dataset.state);
["w4", "w6", "w7"].forEach(wid => byId(wid).onclick());
if (!btn("Применить разметку").disabled) throw Error("применить открыто без отмеченных слов рядом");
if (overlapAnswerText({word_ids: [], speaker: "Борис", drop_word_ids: []}) !== "наложение: один говорящий")
  throw Error("описание пустой разметки");
''')

    def test_asr_overlap_card_listen_buttons_send_combined_answer(self):
        """F2: на карточке сбоя прохода подтверждение прослушивания видно рядом с разметкой,
        а «Применить разметку» закрыто до прослушивания."""
        item = copy.deepcopy(ITEM)
        item["asr_state"] = "disagreement"
        item["listen_fp"] = "fp"
        item["options"] = [{"label": "Я прослушал: слова в стенограмме верны",
                            "decision": {"listened": "words"}},
                           {"label": "Я прослушал: здесь тишина",
                            "decision": {"listened": "silence"}}]
        self.run_page(r'''
if (!btn("Я прослушал: слова в стенограмме верны")) throw Error("нет кнопки прослушивания");
if (!btn("Я прослушал: слова в стенограмме верны").disabled)
  throw Error("прослушивание открыто до прослушивания");
if (!btn("Применить разметку").disabled) throw Error("разметка открыта до прослушивания");
''', item=item)
        self.run_page(r'''
const byId = (wid) => chips().find(x => x.dataset.wordId === wid);
byId("w4").onclick();   // разметка владельца: «становится» — основная речь
const wordsBtn = btn("Я прослушал: слова в стенограмме верны");
if (!wordsBtn || wordsBtn.disabled) throw Error("кнопка прослушивания закрыта после heard");
wordsBtn.onclick(); await new Promise(r => setTimeout(r, 0));
const a = sent[0] || {};
if (a.kind !== "overlap" || a.listened !== "words") throw Error("ответ: " + JSON.stringify(a));
if (JSON.stringify(a.overlap) !== JSON.stringify({word_ids: ["w6", "w7"], speaker: "Борис",
                                                  drop_word_ids: ["w5"]}))
  throw Error("разметка: " + JSON.stringify(a.overlap));
btn("Применить разметку").onclick(); await new Promise(r => setTimeout(r, 0));
if ((sent[1] || {}).listened !== "words") throw Error("применить без прослушивания: " + JSON.stringify(sent[1]));
''', item=item, heard_ids=["r1"])

    def test_old_item_without_overlap_card_keeps_options(self):
        old = copy.deepcopy(ITEM)
        old.pop("overlap_card")
        old["question"] = "Проверьте текст и говорящего."
        old["options"] = [{"label": "Оставить как есть", "decision": {}}]
        from test_place_heard import card_page
        setup = ("api = {voiceMode: null, async answer() { return {}; }, async load() { return {}; }};\n"
                 "answers = {};\n"
                 "man = {version: 'v1', items: [%s], answer_states: {}, card_conditions: {}, conflicts: []};\n"
                 "const c = card(man.items[0]);\n" % json.dumps(old, ensure_ascii=False))
        out = card_page(setup + r'''
if (c.querySelectorAll(".ov-word").length) throw Error("чипы у старой карточки");
if (!c.querySelectorAll("button.opt").length) throw Error("варианты пропали у старой карточки");
''')
        self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
