"""П2-4: звук карточки на одно слово покрывает слово целиком, даже если оно длиннее запаса после места.

t1/t2 карточки (и её отпечаток) не меняются: меняется только конец нарезки звука."""
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-clip-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:                       # данные программы — во временную папку до любого импорта
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_record as DB
import review_pack


def _data(word_end, review=None):
    return {"duration": "00:00:30", "speakers": ["S"],
            "segments": [{"speaker": "S", "start": 9.0, "end": max(word_end, 9.4), "text": "да слово",
                          "words": [{"w": "да", "s": 9.0, "e": 9.4},
                                    {"w": "слово", "s": 10.0, "e": word_end}]}],
            "review": review or [{"id": "r1", "t": 10.0, "t1": 10.0, "t2": 10.0, "speaker": "S",
                                  "text": "слово", "reasons": ["asr"]}]}


QUESTION = [{"id": "r1", "question": "Как правильно?",
             "options": [{"label": "Оставить как есть", "decision": {}}]}]


class ClipCoversPlaceWords(unittest.TestCase):
    def build(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            jp, _md, _rid = DB.new_record(self, data, Path(tmp), "clip")
            calls = []

            def cut(_src, start, stop, out):
                calls.append((start, stop))
                Path(out).write_bytes(b"synthetic clip")
                return max(0.0, start)

            with mock.patch.object(review_pack, "cut_clip", side_effect=cut):
                review_pack.build(jp, QUESTION)
            [card] = review_pack.manifest(jp)["items"]
        return card, calls

    def test_long_single_word_is_cut_to_its_end(self):
        card, calls = self.build(_data(13.56))
        # без наложения — PAD_DEFAULT: 1,5 с до места, 3,5 с после конца слова
        self.assertEqual(calls, [(8.5, 17.06)])
        # место в манифесте прежнее: начало слова; положение места внутри клипа — от начала клипа
        self.assertEqual((card["t1"], card["t2"]), (10.0, 10.0))
        self.assertEqual((card["clip_t1"], card["clip_t2"]), (1.5, 1.5))

    def test_short_word_clip_ends_at_its_end(self):
        card, calls = self.build(_data(10.3))
        self.assertEqual(calls, [(8.5, 13.8)])
        self.assertEqual((card["t1"], card["t2"]), (10.0, 10.0))

    def test_word_end_60_seconds_later_is_capped(self):
        card, calls = self.build(_data(70.0))
        self.assertEqual(calls, [(8.5, 10.0 + review_pack.MAX_WORD_TAIL + 3.5)])
        self.assertEqual((card["t1"], card["t2"]), (10.0, 10.0))

    def test_card_fingerprint_does_not_depend_on_word_end(self):
        short, _ = self.build(_data(10.3))
        long, _ = self.build(_data(13.56))
        # word_ids у двух синтетических записей разные; остальные поля отпечатка совпадают
        short["word_ids"] = long["word_ids"]
        self.assertEqual(review_pack._card_fp(short), review_pack._card_fp(long))

    def test_place_without_words_keeps_old_end(self):
        gap = [{"id": "r1", "t": 20.0, "t1": 20.0, "t2": 22.0, "gap": [20.0, 22.0], "speaker": "S",
                "text": "", "reasons": ["missed"]}]
        _card, calls = self.build(_data(10.3, review=gap))
        self.assertEqual(calls, [(18.5, 25.5)])          # пропуск — PAD_DEFAULT: 1,5 с до и 3,5 с после

    def test_interval_of_two_replies_ends_after_the_other_speakers_long_word(self):
        """T363-1: у пропуска и «модели расходятся» конец звука — по словам всего интервала, не одной реплики."""
        segments = [{"speaker": "S", "start": 20.5, "end": 20.8, "text": "да",
                     "words": [{"w": "да", "s": 20.5, "e": 20.8}]},
                    {"speaker": "T", "start": 21.5, "end": 24.0, "text": "длинное",
                     "words": [{"w": "длинное", "s": 21.5, "e": 24.0}]}]
        places = {"пропуск": {"reasons": ["missed"], "text": ""},
                  "модели расходятся": {"reasons": ["asr"], "text": "да",
                                        "asr_problem": {"model": "whisper", "state": "disagreement",
                                                        "words_from": []}}}
        for label, extra in places.items():
            with self.subTest(label):
                data = _data(10.3, review=[{"id": "r1", "t": 20.0, "t1": 20.0, "t2": 22.0, "gap": [20.0, 22.0],
                                            "speaker": "S", **extra}])
                data["segments"] += segments
                card, calls = self.build(data)
                self.assertEqual(calls, [(18.5, 27.5)])
                self.assertEqual((card["t1"], card["t2"]), (20.0, 22.0))


class ClipEnd(unittest.TestCase):
    def test_ignores_bad_ends(self):
        words = [{"s": 1.0, "e": None}, {"s": 1.0, "e": float("nan")}, {"s": 1.0, "e": True}, {"s": 1.0}]
        self.assertEqual(review_pack._clip_end(1.0, words), 1.0)
        self.assertEqual(review_pack._clip_end(1.0, [{"s": 1.0, "e": 4.2}]), 4.2)
        self.assertEqual(review_pack._clip_end(5.0, [{"s": 1.0, "e": 4.2}]), 5.0)

    def test_wrong_word_end_is_capped(self):
        """O363-1: ошибочный конец слова (+60 с) не растягивает клип: не дальше t2 + MAX_WORD_TAIL."""
        self.assertEqual(review_pack._clip_end(10.0, [{"s": 10.0, "e": 70.0}]), 10.0 + review_pack.MAX_WORD_TAIL)
        self.assertEqual(review_pack._clip_end(10.0, [{"s": 10.0, "e": 14.9}]), 14.9)


if __name__ == "__main__":
    unittest.main()
