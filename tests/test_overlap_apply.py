"""PR-2 карточки «Наложение»: применение решения overlap в transcript.apply_review.

Синтетика (murco-подобно): реплика Анны из 10 слов, внутри — вставка Бориса из трёх слов,
перед ней дубль «водки.»; следом реплика Веры. Решение режет реплику прогонами разметки на
Анна/Борис/Анна, дубль удаляется второй правкой журнала; «один говорящий» (пустой диапазон)
ничего не меняет. Отказы: диапазон через две реплики, протухший word_id, место человека
агентом, слово человека агентом, пересечение диапазонов в одной пачке и в preflight (А7), слова вне окна
сохранённой зоны места и место без зоны (F1).
Resolver-фикстура — по образцу test_conspect_audio (настоящая база, конспект на ревизии после разрезания).
"""
import atexit
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rt-overlap-apply-data-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import conspect_audio  # noqa: E402
import db_record as DB  # noqa: E402
import paths  # noqa: E402
import recordings  # noqa: E402
import review_answers  # noqa: E402
import storage  # noqa: E402
import transcript  # noqa: E402


def _word(wid, text, start):
    return {"word_id": wid, "w": text, "s": round(start, 2), "e": round(start + 0.3, 2), "c": 0.9}


def fixture(*, place_status="open", touched=None, with_zone=True, edited=None):
    texts = ["первое", "предложение", "говорит", "водки.", "И",
             "русской", "водки,", "а", "потом", "конец"]
    words = [_word(f"w{i + 1}", text, i * 0.35) for i, text in enumerate(texts)]
    if touched:
        next(w for w in words if w["word_id"] == touched)["by"] = "human"
    if edited:
        # прежняя правка агента по карточке: слово правил не человек и не эта карточка
        next(w for w in words if w["word_id"] == edited)["edited"] = "r0"
        next(w for w in words if w["word_id"] == edited)["by"] = "claude"
    seg_a = {"segment_id": "seg-a", "speaker": "Анна", "label": "speaker-1",
             "start": words[0]["s"], "end": words[-1]["e"],
             "text": " ".join(texts), "words": words}
    words_b = [_word("w11", "следом", 5.0), _word("w12", "реплика", 5.4)]
    seg_b = {"segment_id": "seg-b", "speaker": "Вера", "label": "speaker-3",
             "start": 5.0, "end": 5.7, "text": "следом реплика", "words": words_b}
    return {"file": "x", "duration": "00:00:10", "speakers": ["Анна", "Борис", "Вера"],
            "speaker_names": {"speaker-1": "Анна", "speaker-2": "Борис", "speaker-3": "Вера"},
            "segments": [seg_a, seg_b],
            "review": [
                {"id": "r1", "status": place_status, "text": "водки. И русской водки,",
                 "t": 1.05, "t1": 1.05, "t2": 2.4, "speaker": "Анна", "reasons": ["overlap"],
                 "word_ids": ["w4", "w5", "w6", "w7"],
                 # зона пересекает w4–w7; расширенное окно — w3–w8 (соседи внутри сегмента)
                 **({"overlap_zone": {"start": 1.3, "end": 2.3, "tracks": [], "flat_indexes": [3, 4, 5, 6]}}
                    if with_zone else {})},
                {"id": "r2", "status": "open", "text": "потом конец",
                 "t": 2.8, "t1": 2.8, "t2": 3.45, "speaker": "Анна", "reasons": ["voice"],
                 "word_ids": ["w9", "w10"],
                 "overlap_zone": {"start": 2.0, "end": 2.6, "tracks": [], "flat_indexes": [5, 6, 7]}}],
            "edits": []}


def decision(**overlap):
    body = {"word_ids": ["w5", "w6", "w7"], "speaker": "Борис", "drop_word_ids": ["w4"]}
    body.update(overlap)
    return {"id": "r1", "overlap": body}


class OverlapApplyCase(unittest.TestCase):
    def record(self, **kwargs):
        folder = Path(tempfile.mkdtemp(prefix="overlap-apply-record-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        jp, md, _rid = DB.new_record(self, fixture(**kwargs), folder)
        return jp, md

    def record_on_real_store(self, **kwargs):
        """Запись настоящей базой по образцу ConspectAudioCase.create_recording (test_conspect_audio)."""
        base = Path(tempfile.mkdtemp(prefix="overlap-resolver-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        audio_dir = base / "audio-place"
        audio_dir.mkdir()
        audio = audio_dir / "synthetic.wav"
        audio.write_bytes(b"synthetic audio overlap")
        patcher = mock.patch.object(paths, "STATE_DB", base / "state.sqlite3")
        patcher.start()
        self.addCleanup(patcher.stop)
        store = storage.initialize(base / "state.sqlite3", initial_display_name="Тест")
        self.addCleanup(store.close)
        ctx = recordings.operation_context(store, "human")
        layout = recordings.document_layout(audio)
        layout["root"].mkdir()
        root_id, doc_paths = recordings.prepare_new_layout(store, layout["root"], layout["paths"])
        data0 = fixture(**kwargs)
        payload = {k: v for k, v in data0.items() if k != "review"}
        payload["file"] = audio.name
        payload["audio_sha256"] = hashlib.sha256(audio.read_bytes()).hexdigest()
        rid = str(uuid.uuid4())
        store.create_recording_with_document(
            rid, recordings.normalize_location(audio), payload,
            DB.with_place_uids({"review": data0["review"]}), str(uuid.uuid4()), ctx,
            root_id=root_id, generated_at="2026-12-15T00:00:00Z",
            document_paths=doc_paths, audio_path=audio)
        recordings.materialize_recording(store, rid)
        return store, ctx, root_id, rid, layout["root"] / doc_paths["json"], layout["root"] / doc_paths["md"]

    @staticmethod
    def flat(data):
        return [w for s in data["segments"] for w in s["words"]]

    @staticmethod
    def place(data, rid):
        return next(i for i in data["review"] if i["id"] == rid)


class SplitAndDropTests(OverlapApplyCase):
    def test_murco_like_split_drop_md_and_resolver(self):
        store, ctx, root_id, rid, jp, md = self.record_on_real_store()
        before = {w["word_id"]: (w["w"], w["s"], w["e"]) for w in self.flat(transcript.load(jp))}
        data, rep = transcript.apply_review(jp, md, [decision()], by="human")
        self.assertEqual(rep["applied"], 1, rep)
        self.assertEqual(rep["successful_ids"], ["r1"])
        self.assertFalse(rep.get("conflicts"), rep)
        segs = data["segments"]
        self.assertEqual([s["speaker"] for s in segs[:3]], ["Анна", "Борис", "Анна"])
        self.assertEqual([s["text"] for s in segs[:3]],
                         ["первое предложение говорит", "И русской водки,", "а потом конец"])
        self.assertEqual(segs[1]["label"], "speaker-2")   # имя вставки -> метка через speaker_names
        self.assertEqual(segs[3]["speaker"], "Вера")
        # плоский порядок, word_id и времена целы, дубль удалён
        self.assertEqual([w["word_id"] for w in self.flat(data)],
                         ["w1", "w2", "w3", "w5", "w6", "w7", "w8", "w9", "w10", "w11", "w12"])
        for w in self.flat(data):
            self.assertEqual((w["w"], w["s"], w["e"]), before[w["word_id"]])
        insert = [w for w in self.flat(data) if w["word_id"] in ("w5", "w6", "w7")]
        self.assertTrue(all(w.get("provenance", {}).get("speaker", {}).get("by") == "human"
                            for w in insert), insert)
        self.assertEqual(self.place(data, "r1")["status"], "resolved")
        self.assertEqual(self.place(data, "r1")["word_ids"], ["w5", "w6", "w7"])
        # обе мутации видны в журнале отдельными правками
        edits = [e for e in data["edits"] if e["id"] == "r1"]
        self.assertEqual(len(edits), 2, edits)
        self.assertEqual(edits[0]["overlap"]["word_ids"], ["w5", "w6", "w7"])
        self.assertEqual(edits[0]["after"], {"text": "И русской водки,", "speaker": "Борис"})
        self.assertEqual(edits[1].get("overlap_drop"), ["w4"])
        # MD рендерится из разрезанной стенограммы
        rendered = transcript.render_md(data)
        self.assertIn("Борис**: И русской водки,", rendered)
        self.assertNotIn("говорит водки.", rendered)
        self.assertIn("Борис:** И русской водки,", Path(md).read_text(encoding="utf-8"))
        # resolver по цитате через перенесённые слова: конспект на ревизии после разрезания — complete
        revision = store.get_current(rid)["transcript"]["revision"]
        self.assertEqual(revision, 2)
        payload = {"version": 2, "template": "Раздел.", "name": "synthetic",
                   "recording_id": rid, "source_revision": revision,
                   "evidence": [{"text": "цитата через вставку",
                                 "evidence": ["w3", "w5", "w6", "w7", "w8"]},
                                {"text": "цитата с дублем", "evidence": ["w4", "w5"]}]}
        conspect_id = str(uuid.uuid4())
        store.save_conspect(rid, conspect_id, "synthetic", revision, None, payload,
                            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                            b"# synthetic\n", "synthetic.conspect.json",
                            "synthetic.conspect.md", root_id, str(uuid.uuid4()), ctx)
        result = conspect_audio.resolve(store, conspect_id, 1, section_index=0)
        self.assertEqual(result["completeness"], "complete")
        self.assertEqual(result["word_ids"], ["w3", "w5", "w6", "w7", "w8"])
        self.assertEqual([w["w"] for w in result["words"]],
                         ["говорит", "И", "русской", "водки,", "а"])
        # цитата по удалённому дублю — честная неполнота resolver на той же ревизии
        preview = conspect_audio.preview_places(store, conspect_id, 1)
        by_index = {p["section_index"]: p for p in preview["places"] if p["kind"] == "section"}
        self.assertEqual(by_index[0]["completeness"], "complete")
        self.assertEqual(by_index[1]["completeness"], "incomplete")
        self.assertEqual(by_index[1]["error"]["code"], "word_not_found")

    def test_place_word_ids_narrowed_to_insert(self):
        """F5 приёмки №395: после разметки место ссылается только на оставшиеся слова вставки."""
        jp, md = self.record()
        data, rep = transcript.apply_review(
            jp, md, [decision(word_ids=["w5", "w6"], drop_word_ids=[])], by="human")
        self.assertEqual(rep["applied"], 1, rep)
        self.assertEqual(self.place(data, "r1")["word_ids"], ["w5", "w6"])

    def test_one_speaker_empty_ranges_keep_everything(self):
        jp, md = self.record()
        before = transcript.load(jp)
        data, rep = transcript.apply_review(
            jp, md, [{"id": "r1", "overlap": {"word_ids": [], "speaker": "Борис",
                                               "drop_word_ids": []}}], by="human")
        self.assertEqual((rep["applied"], rep["kept"]), (0, 1), rep)
        self.assertEqual([(s["speaker"], s["text"]) for s in data["segments"]],
                         [(s["speaker"], s["text"]) for s in before["segments"]])
        self.assertEqual([w["word_id"] for w in self.flat(data)],
                         [w["word_id"] for w in self.flat(before)])
        self.assertEqual(data["edits"], before["edits"])
        self.assertEqual(self.place(data, "r1")["status"], "resolved")


class RefusalTests(OverlapApplyCase):
    def unchanged(self, jp, before):
        data = transcript.load(jp)
        self.assertEqual(data["segments"], before["segments"])
        self.assertEqual(data["edits"], before["edits"])

    def test_range_across_two_segments_refused(self):
        jp, md = self.record()
        before = transcript.load(jp)
        _data, rep = transcript.apply_review(jp, md, [decision(word_ids=["w10", "w11"],
                                                              drop_word_ids=[])], by="human")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertIn("не в одной реплике", rep["conflicts"][0]["why"])
        self.assertEqual(self.place(transcript.load(jp), "r1")["status"], "open")
        self.unchanged(jp, before)

    def test_other_replica_range_refused_f1(self):
        # F1: место r1 (окно w4–w7 у Анны) — диапазон из реплики Веры не принимается.
        jp, md = self.record()
        before = transcript.load(jp)
        _data, rep = transcript.apply_review(
            jp, md, [decision(word_ids=["w11", "w12"], drop_word_ids=[])], by="human")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertIn("вне окна зоны", rep["conflicts"][0]["why"])
        self.assertEqual(self.place(transcript.load(jp), "r1")["status"], "open")
        self.unchanged(jp, before)

    def test_word_outside_expanded_zone_window_refused(self):
        jp, md = self.record()
        before = transcript.load(jp)
        _data, rep = transcript.apply_review(
            jp, md, [decision(word_ids=["w1", "w5"], drop_word_ids=[])], by="human")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertIn("вне окна зоны", rep["conflicts"][0]["why"])
        self.assertIn("w1", rep["conflicts"][0]["why"])
        self.unchanged(jp, before)

    def test_place_without_saved_zone_refused(self):
        jp, md = self.record(with_zone=False)
        before = transcript.load(jp)
        _data, rep = transcript.apply_review(jp, md, [decision()], by="human")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertIn("нет сохранённой зоны", rep["conflicts"][0]["why"])
        self.unchanged(jp, before)

    def test_stale_word_ids_refused(self):
        for label, dec in (("range", decision(word_ids=["w5", "nope-x"])),
                           ("drop", decision(drop_word_ids=["nope-y"]))):
            with self.subTest(missing=label):
                jp, md = self.record()
                before = transcript.load(jp)
                _data, rep = transcript.apply_review(jp, md, [dec], by="human")
                self.assertEqual(rep["applied"], 0, rep)
                self.assertIn("нет в текущей стенограмме", rep["conflicts"][0]["why"])
                self.unchanged(jp, before)

    def test_human_place_not_touched_by_agent(self):
        jp, md = self.record(place_status="human")
        before = transcript.load(jp)
        _data, rep = transcript.apply_review(jp, md, [decision()], by="claude")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertIn("место оставлено человеку", rep["conflicts"][0]["why"])
        self.unchanged(jp, before)

    def test_human_touched_word_not_touched_by_agent(self):
        jp, md = self.record(touched="w5")
        before = transcript.load(jp)
        _data, rep = transcript.apply_review(jp, md, [decision()], by="claude")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertEqual([c.get("kept_edits") for c in rep["conflicts"]], [["human"]])
        self.unchanged(jp, before)

    def test_dropped_duplicate_with_prior_agent_edit_refused(self):
        """F3 приёмки №395: удаление дубля проходит общий overwrite_refusal, как обычное удаление слова."""
        jp, md = self.record(edited="w4")
        before = transcript.load(jp)
        _data, rep = transcript.apply_review(jp, md, [decision()], by="claude")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertEqual([c.get("kept_edits") for c in rep["conflicts"]], [["r0"]])
        self.assertIn("правкой агента", rep["conflicts"][0]["why"])
        self.unchanged(jp, before)

    def test_dropped_duplicate_with_prior_edit_overwritten_by_human(self):
        """Человек поверх прежней правки агента проходит, как при обычном ответе."""
        jp, md = self.record(edited="w4")
        data, rep = transcript.apply_review(jp, md, [decision()], by="human")
        self.assertEqual(rep["applied"], 1, rep)
        self.assertNotIn("w4", [w["word_id"] for w in self.flat(data)])

    def test_intersecting_ranges_in_one_batch_refused(self):
        jp, md = self.record()
        before = transcript.load(jp)
        decisions = [decision(),
                     {"id": "r2", "overlap": {"word_ids": ["w7", "w8"], "speaker": "Вера",
                                              "drop_word_ids": []}}]
        _data, rep = transcript.apply_review(jp, md, decisions, by="human")
        self.assertEqual(rep["applied"], 0, rep)
        self.assertEqual(len(rep["conflicts"]), 2, rep)
        self.assertTrue(all("пересекается" in c["why"] for c in rep["conflicts"]), rep)
        self.unchanged(jp, before)


class PreflightTests(OverlapApplyCase):
    def test_preflight_sees_overlap_range_not_only_place_words(self):
        jp, md = self.record()
        DB.set_pack(jp, {"items": [{"id": "r1", "word_ids": ["w1"]},
                                   {"id": "r2", "word_ids": ["w9"]}]})
        with_overlap = [{"id": "r1", "overlap": {"word_ids": ["w9", "w10"], "speaker": "Борис"}},
                        {"id": "r2", "speaker": "Вера"}]
        conflicts = review_answers.preflight_answers(jp, md, with_overlap, {})
        self.assertEqual([c["cards"] for c in conflicts], [["r1", "r2"]], conflicts)
        without_overlap = [{"id": "r1", "speaker": "Борис"}, {"id": "r2", "speaker": "Вера"}]
        self.assertEqual(review_answers.preflight_answers(jp, md, without_overlap, {}), [])


if __name__ == "__main__":
    unittest.main()
