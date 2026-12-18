"""Поле overlap_zone места с причиной overlap (PR-1 карточки «Наложение», только данные).

Предвыбор хранится индексами плоского списка сборки: на этапе worker._review_places word_id ещё нет
(их ставит сохранение). Дубль-кандидат ищется в окне «предвыбор и по одному соседу с каждой стороны»:
на границе зоны дубль может оказаться перед предвыбором или внутри пересечения, а его повтор — следующим
словом. Только синтетика.
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="rt-overlap-zone-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP

import transcript  # noqa: E402
import worker  # noqa: E402
import words  # noqa: E402


def murco_like():
    """Слова вокруг зоны [1,2; 2,3]: пересечение — индексы 2,3,4; дубль 3 повторяется в индексе 5."""
    texts = ["начало", "культура", "становится", "лишний.", "русской", "лишний,", "потом"]
    return [{"w": t, "s": 0.5 * i, "e": 0.5 * i + 0.4} for i, t in enumerate(texts)]


TRACKS = [(0.0, 5.0, "SPEAKER_01"), (1.5, 2.3, "SPEAKER_00"), (9.0, 10.0, "SPEAKER_02")]


class OverlapZoneHintTests(unittest.TestCase):
    def test_zone_gives_preselection_duplicate_and_tracks(self):
        hint = worker._overlap_zone_hint(murco_like(), [(1.2, 2.3)], TRACKS, 1.0, 2.4)
        self.assertEqual(hint["start"], 1.2)
        self.assertEqual(hint["end"], 2.3)
        self.assertEqual(hint["flat_indexes"], [2, 3, 4])
        self.assertEqual(hint["duplicate_flat_index"], 3)
        self.assertEqual(hint["tracks"], [
            {"label": "SPEAKER_01", "start": 0.0, "end": 5.0},
            {"label": "SPEAKER_00", "start": 1.5, "end": 2.3}])

    def test_duplicate_before_preselection(self):
        texts = ["альфа", "повтор", "бета", "повтор", "гамма"]
        ws = [{"w": t, "s": float(i), "e": float(i) + 0.5} for i, t in enumerate(texts)]
        hint = worker._overlap_zone_hint(ws, [(2.0, 4.0)], [], 2.0, 3.5)
        self.assertEqual(hint["flat_indexes"], [2, 3])
        self.assertEqual(hint["duplicate_flat_index"], 1)

    def test_no_zone_no_field(self):
        self.assertIsNone(worker._overlap_zone_hint(murco_like(), [], TRACKS, 1.0, 2.4))

    def test_zone_without_intersecting_words_no_field(self):
        self.assertIsNone(worker._overlap_zone_hint(murco_like(), [(8.0, 9.0)], TRACKS, 8.0, 9.0))

    def test_no_duplicate_zone_only(self):
        ws = murco_like()
        ws[5] = {"w": "другой,", "s": 2.5, "e": 2.9}
        hint = worker._overlap_zone_hint(ws, [(1.2, 2.3)], TRACKS, 1.0, 2.4)
        self.assertEqual(hint["flat_indexes"], [2, 3, 4])
        self.assertNotIn("duplicate_flat_index", hint)

    def test_touching_zone_boundary_is_not_intersection(self):
        """Касание границы зоны (конец зоны = начало места, конец слова = начало зоны) — не пересечение."""
        ws = [{"w": "a", "s": 0.0, "e": 1.0}, {"w": "b", "s": 2.0, "e": 2.5}]
        self.assertIsNone(worker._overlap_zone_hint(ws, [(1.0, 2.0)], [], 2.0, 3.0))
        self.assertIsNone(worker._overlap_zone_hint(ws, [(1.0, 2.0)], [], 0.0, 1.0))
        # пересечение хотя бы одним концом внутрь зоны принимается
        self.assertIsNotNone(worker._overlap_zone_hint(ws, [(0.5, 1.5)], [], 0.9, 1.1))

    def test_all_intersecting_zones_not_only_first(self):
        """Место задевает две зоны: берутся обе (интервал от первой до последней), предвыбор и треки — по любой
        из них, слово в промежутке между зонами в предвыбор не попадает."""
        ws = [{"w": f"w{i}", "s": float(i), "e": float(i + 1)} for i in range(5)]
        tracks = [(0.0, 1.0, "A"), (2.0, 3.0, "B"), (4.0, 5.0, "C")]
        hint = worker._overlap_zone_hint(ws, [(0.2, 0.8), (2.2, 2.8)], tracks, 0.0, 3.0)
        self.assertEqual((hint["start"], hint["end"]), (0.2, 2.8))
        self.assertEqual(hint["zones"], [[0.2, 0.8], [2.2, 2.8]])
        self.assertEqual(hint["flat_indexes"], [0, 2])
        self.assertEqual([t["label"] for t in hint["tracks"]], ["A", "B"])


class BrokenAnnotation:
    """Разметка, которая не читается: itertracks падает."""

    def itertracks(self, yield_label=False):
        raise RuntimeError("битая разметка")


class BadTimesAnnotation:
    """Разметка с нечисловым временем отрезка."""

    def itertracks(self, yield_label=False):
        yield SimpleNamespace(start="x", end=None), None, "SPEAKER_00"


class OverlapRegionsRobustTests(unittest.TestCase):
    def test_broken_annotation_gives_no_zones(self):
        self.assertEqual(words.overlap_regions(BrokenAnnotation()), [])
        self.assertEqual(words.overlap_regions(BadTimesAnnotation()), [])
        self.assertEqual(words.overlap_regions(None), [])


class FakeAnnotation:
    """Неисключающая разметка pyannote: itertracks(yield_label=True) по списку (начало, конец, метка)."""

    def __init__(self, tracks):
        self.tracks = tracks

    def itertracks(self, yield_label=False):
        for s, e, lbl in self.tracks:
            yield SimpleNamespace(start=s, end=e), None, lbl


class ReviewPlacesOverlapZoneTests(unittest.TestCase):
    def test_overlap_place_carries_zone_hint(self):
        sources = []
        for w in murco_like():
            sources.append({**w, "spk": "Борис", "margin": 1.0, "margin_unmeasured": True, "c": 1.0})
        segments = [{"speaker": "Борис", "words": [{**w, "_flags_src": w} for w in sources]}]
        ann = FakeAnnotation([(0.0, 5.0, "SPEAKER_01"), (1.5, 2.3, "SPEAKER_00")])
        items, _, _ = worker._review_places(sources, segments, [], ann, {"review_missed": False}, {},
                                            {"whisper": [], "other": []}, {})
        [item] = [it for it in items if "overlap" in it.get("reasons", [])]
        self.assertEqual(item["overlap_zone"]["start"], 1.5)
        self.assertEqual(item["overlap_zone"]["end"], 2.3)
        self.assertEqual(item["overlap_zone"]["flat_indexes"], [3, 4])
        self.assertEqual(item["overlap_zone"]["duplicate_flat_index"], 3)
        self.assertEqual([t["label"] for t in item["overlap_zone"]["tracks"]],
                         ["SPEAKER_01", "SPEAKER_00"])

    def test_broken_annotation_does_not_break_review_places(self):
        """Битая разметка не роняет обработку: зон наложения нет, места строятся дальше."""
        sources = [{**w, "spk": "Борис", "margin": 1.0, "margin_unmeasured": True, "c": 1.0}
                   for w in murco_like()]
        segments = [{"speaker": "Борис", "words": [{**w, "_flags_src": w} for w in sources]}]
        items, _thr, overlaps = worker._review_places(
            sources, segments, [], BrokenAnnotation(), {"review_missed": False}, {},
            {"whisper": [], "other": []}, {})
        self.assertEqual(overlaps, [])
        self.assertTrue(all("overlap_zone" not in it for it in items))


class OldPlaceWithoutFieldTests(unittest.TestCase):
    def test_place_without_overlap_zone_reads_as_before(self):
        data = {"segments": [{"speaker": "Борис", "words": [
            {"word_id": "w0", "w": "начало", "s": 0.0, "e": 0.4},
            {"word_id": "w1", "w": "русской", "s": 1.0, "e": 1.4}]}],
            "review": [{"id": "r1", "seg": 0, "w1": 1, "w2": 2, "t": 1.0, "t1": 1.0, "t2": 1.0,
                        "reasons": ["overlap"], "text": "русской", "word_ids": ["w1"]}]}
        item = json.loads(json.dumps(data))["review"][0]     # старая запись: поля нет совсем
        self.assertIsNone(item.get("overlap_zone"))
        self.assertEqual(transcript.place_words(data, item), (["w1"], False))


if __name__ == "__main__":
    unittest.main()
