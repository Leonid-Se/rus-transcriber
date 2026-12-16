"""PR D1: строгий resolver «место свёртки → слова исходной ревизии → звук».

Синтетика на настоящей sqlite-базе: свёртка сохранена на ревизии стенограммы 1,
ревизия 2 меняет и удаляет её слова — resolver обязан читать только ревизию 1.
Backend нарезки в тестах подменяется, кроме одного настоящего ffmpeg-клипа.
Отдельно: параллельные сборки клипов и сценарии «другая база» / чужая привязка аудио.
"""
import contextlib
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from unittest import mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if "paths" not in sys.modules and "RUS_TRANSCRIBER_DATA" not in os.environ:
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-conspect-audio-data-")

import conspect_audio  # noqa: E402
import recordings  # noqa: E402
import storage  # noqa: E402


def uid():
    return str(uuid.uuid4())


def word(word_id, text, start, end):
    return {"word_id": word_id, "w": text, "s": start, "e": end}


def default_words():
    return [word("w1", "один", 0.10, 0.40), word("w2", "два", 0.50, 0.80),
            word("w3", "три", 0.90, 1.20), word("w4", "четыре", 1.30, 1.60),
            word("w5", "пять", 1.70, 2.00)]


class SpyStore:
    """Настоящий store с записью вызовов чтения — чем именно пользовался resolver."""

    def __init__(self, store):
        self._store = store
        self.conspect_calls = []
        self.revision_calls = []

    def __getattr__(self, name):
        return getattr(self._store, name)

    def get_conspect(self, conspect_id, revision=None):
        self.conspect_calls.append((conspect_id, revision))
        return self._store.get_conspect(conspect_id, revision)

    def get_revision(self, recording_id, kind, revision):
        self.revision_calls.append((recording_id, kind, revision))
        return self._store.get_revision(recording_id, kind, revision)


class RevisionPayloadStore(SpyStore):
    """Подменяет только payload снимка ревизии, оставляя аудио и базу настоящими."""

    def __init__(self, store, payload):
        super().__init__(store)
        self.payload = payload

    def get_revision(self, recording_id, kind, revision):
        self.revision_calls.append((recording_id, kind, revision))
        result = self._store.get_revision(recording_id, kind, revision)
        result["payload"] = copy.deepcopy(self.payload)
        return result


class ConspectAudioCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="conspect-audio-"))
        self.store = storage.initialize(self.base / "state.sqlite3", initial_display_name="Тест")
        self.addCleanup(self._cleanup)
        self.ctx = recordings.operation_context(self.store, "human")
        self.audio_dir = self.base / "audio-place"
        self.audio_dir.mkdir()
        self.source = self.audio_dir / "synthetic.wav"
        self.source.write_bytes(b"synthetic audio D1")
        self.rid = None
        self.doc_root = None
        self.doc_root_id = None

    def _cleanup(self):
        self.store.close()
        shutil.rmtree(self.base, ignore_errors=True)

    def create_recording(self, words=None, *, audio_sha="auto"):
        words = default_words() if words is None else words
        layout = recordings.document_layout(self.source)
        layout["root"].mkdir()
        self.doc_root_id, doc_paths = recordings.prepare_new_layout(
            self.store, layout["root"], layout["paths"])
        self.doc_root = layout["root"]
        payload = {"file": self.source.name, "duration": 3.0, "speakers": ["Спикер 1"],
                   "segments": [{"segment_id": "seg1", "speaker": "Спикер 1", "start": 0.0, "end": 3.0,
                                 "text": " ".join(item.get("w", "") for item in words), "words": words}]}
        if audio_sha == "auto":
            payload["audio_sha256"] = hashlib.sha256(self.source.read_bytes()).hexdigest()
        elif audio_sha is not None:
            payload["audio_sha256"] = audio_sha
        self.rid = uid()
        self.store.create_recording_with_document(
            self.rid, recordings.normalize_location(self.source), payload, {"review": []},
            uid(), self.ctx, root_id=self.doc_root_id, generated_at="2026-12-15T00:00:00Z",
            document_paths=doc_paths, audio_path=self.source)
        recordings.materialize_recording(self.store, self.rid)
        return self.rid

    def conspect_payload(self, **changes):
        payload = {"version": 2, "template": "Раздел.", "name": "synthetic",
                   "recording_id": self.rid, "source_revision": 1,
                   "evidence": [{"text": "Первый раздел.", "evidence": ["w1", "w2", "w3"]},
                                {"text": "Второй раздел.", "evidence": ["w4", "w5"]}],
                   "quotes": {"1": {"parts": [{"t1": 0.1, "t2": 0.8, "word_ids": ["w1", "w2"]},
                                              {"t1": 1.3, "t2": 2.0, "word_ids": ["w4", "w5"]}],
                                    "author": "один два … четыре пять", "speaker": "Спикер 1",
                                    "base": "один два четыре пять", "last": "один два четыре пять"}}}
        payload.update(changes)
        return payload

    def save_conspect(self, payload, name="synthetic"):
        conspect_id = uid()
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.store.save_conspect(
            self.rid, conspect_id, name, 1, None, payload, data, b"# synthetic\n",
            f"{name}.conspect.json", f"{name}.conspect.md", self.doc_root_id, uid(), self.ctx)
        return conspect_id

    def commit_rev2(self, words):
        current = self.store.get_current(self.rid)
        transcript = copy.deepcopy(current["transcript"]["payload"])
        transcript["segments"][0]["words"] = words
        transcript["segments"][0]["text"] = " ".join(item.get("w", "") for item in words)
        self.store.commit_change_with_document(
            self.rid, {"source_revision": 1, "review_revision": 1}, uid(), self.ctx,
            transcript=transcript, review={"review": []}, root_id=self.doc_root_id,
            generated_at="2026-12-15T00:01:00Z")
        recordings.materialize_recording(self.store, self.rid)

    def backend(self, calls, *, fail=False):
        def cut(src, start, stop, out):
            calls.append((str(src), start, stop, str(out)))
            if fail:
                raise RuntimeError("ffmpeg synthetic failure")
            Path(out).write_bytes(b"fake-clip")
            return start
        return cut

    def db_counts(self):
        tables = ("operations", "transcript_revisions", "review_revisions",
                  "conspect_revisions", "document_versions")
        return {table: self.store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in tables}

    def doc_files_digest(self):
        return {path.relative_to(self.doc_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(self.doc_root.rglob("*")) if path.is_file()}


class ResolveOnRealStoreTests(ConspectAudioCase):
    def test_reads_only_revision_1_after_revision_2_changes_and_deletes_words(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        self.commit_rev2([word("w1", "ИЗМЕНЕНО", 9.0, 9.5), word("w3", "три", 8.0, 8.4),
                          word("w4", "четыре", 1.30, 1.60), word("w5", "пять", 1.70, 2.00)])
        spy = SpyStore(self.store)
        result = conspect_audio.resolve(spy, conspect_id, 1, section_index=0)
        self.assertEqual(spy.conspect_calls, [(conspect_id, 1)])
        self.assertEqual(spy.revision_calls, [(self.rid, "transcript", 1)])
        self.assertEqual(result["source_revision"], 1)
        self.assertEqual(result["word_ids"], ["w1", "w2", "w3"])
        self.assertEqual([item["w"] for item in result["words"]], ["один", "два", "три"])
        self.assertEqual((result["t1"], result["t2"]), (0.10, 1.20))
        self.assertEqual(result["completeness"], "complete")
        quote = conspect_audio.resolve(spy, conspect_id, 1, quote_id="1")
        self.assertEqual(quote["word_ids"], ["w1", "w2", "w4", "w5"])
        self.assertEqual([item["w"] for item in quote["words"]], ["один", "два", "четыре", "пять"])
        self.assertEqual([(part["t1"], part["t2"]) for part in quote["parts"]], [(0.10, 0.80), (1.30, 2.00)])
        self.assertEqual(spy.revision_calls, [(self.rid, "transcript", 1)] * 2)

    def test_exactly_one_selector_is_required(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        cases = ({"section_index": 0, "quote_id": "1"}, {}, {"section_index": -1},
                 {"section_index": True}, {"section_index": "0"}, {"quote_id": ""}, {"quote_id": 1})
        for selector in cases:
            with self.subTest(selector=selector):
                with self.assertRaises(conspect_audio.ResolveError) as raised:
                    conspect_audio.resolve(self.store, conspect_id, 1, **selector)
                self.assertEqual(raised.exception.code, "invalid_selector")

    def test_missing_conspect_or_revision_is_refused(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        for args in ((uid(), 1), (conspect_id, 99)):
            with self.subTest(args=args):
                with self.assertRaises(conspect_audio.ResolveError) as raised:
                    conspect_audio.resolve(self.store, args[0], args[1], section_index=0)
                self.assertEqual(raised.exception.code, "conspect_not_found")

    def test_missing_words_are_reported_together_and_no_clip_is_built(self):
        self.create_recording()
        payload = self.conspect_payload(
            evidence=[{"text": "x", "evidence": ["w1", "nope-a", "w2", "nope-b"]}])
        conspect_id = self.save_conspect(payload)
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual(raised.exception.code, "word_not_found")
        self.assertEqual(raised.exception.missing_word_ids, ["nope-a", "nope-b"])
        calls = []
        with self.assertRaises(conspect_audio.ResolveError):
            conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                      out_dir=self.base / "clips", cut_clip=self.backend(calls))
        self.assertEqual(calls, [])

    def test_duplicate_word_id_in_evidence_is_refused(self):
        self.create_recording()
        payload = self.conspect_payload(evidence=[{"text": "x", "evidence": ["w1", "w2", "w1"]}])
        conspect_id = self.save_conspect(payload)
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual(raised.exception.code, "duplicate_word_id")
        self.assertEqual(raised.exception.duplicate_word_ids, ["w1"])

    def test_empty_missing_and_out_of_range_sections_are_refused(self):
        self.create_recording()
        payloads = [
            (self.conspect_payload(evidence=[{"text": "x", "evidence": []}]), "empty", 0, "evidence_empty"),
            (self.conspect_payload(), "range", 99, "section_not_found"),
        ]
        no_evidence = self.conspect_payload()
        del no_evidence["evidence"]
        payloads.append((no_evidence, "missing", 0, "evidence_missing"))
        for payload, name, index, code in payloads:
            with self.subTest(code=code):
                conspect_id = self.save_conspect(payload, name)
                with self.assertRaises(conspect_audio.ResolveError) as raised:
                    conspect_audio.resolve(self.store, conspect_id, 1, section_index=index)
                self.assertEqual(raised.exception.code, code)

    def test_word_without_start_time_is_invalid(self):
        words = default_words()
        del words[1]["s"]
        self.create_recording(words)
        conspect_id = self.save_conspect(self.conspect_payload())
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual(raised.exception.code, "word_invalid")
        self.assertEqual(raised.exception.invalid_word_ids, ["w2"])

    def test_quote_parts_keep_separate_ranges(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        result = conspect_audio.resolve(self.store, conspect_id, 1, quote_id="1")
        self.assertEqual([part["word_ids"] for part in result["parts"]], [["w1", "w2"], ["w4", "w5"]])
        self.assertEqual([(part["t1"], part["t2"]) for part in result["parts"]], [(0.10, 0.80), (1.30, 2.00)])
        self.assertEqual((result["t1"], result["t2"]), (0.10, 2.00))
        self.assertEqual(result["warnings"], [])

    def test_quote_old_format_unlinked_and_absent_are_refused(self):
        self.create_recording()
        payload = self.conspect_payload(
            quotes={"9": {"parts": [{"t1": 0.1, "t2": 0.8}], "author": "старая цитата"}},
            unlinked=[{"id": "7", "quote": "не найдено", "why": "none", "at": [0, 1]}])
        conspect_id = self.save_conspect(payload)
        for quote_id, code in (("9", "quote_unlinked"), ("7", "quote_unlinked"), ("absent", "quote_not_found")):
            with self.subTest(quote_id=quote_id):
                with self.assertRaises(conspect_audio.ResolveError) as raised:
                    conspect_audio.resolve(self.store, conspect_id, 1, quote_id=quote_id)
                self.assertEqual(raised.exception.code, code)

    def test_noncontiguous_section_words_warn_about_intervening_words(self):
        self.create_recording()
        payload = self.conspect_payload(evidence=[{"text": "x", "evidence": ["w1", "w3", "w5"]}])
        conspect_id = self.save_conspect(payload)
        result = conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual(result["word_ids"], ["w1", "w3", "w5"])
        self.assertEqual(result["completeness"], "complete")
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(result["warnings"][0]["code"], "noncontiguous_words")
        self.assertEqual(result["warnings"][0]["intervening_word_ids"], ["w2", "w4"])

    def test_invalid_intervening_words_are_structured_errors(self):
        self.create_recording()
        payload = self.conspect_payload(evidence=[{"text": "x", "evidence": ["w1", "w3"]}])
        conspect_id = self.save_conspect(payload)
        source_payload = self.store.get_revision(self.rid, "transcript", 1)["payload"]
        variants = {
            "no_text": lambda item: item.pop("w"),
            "non_string_text": lambda item: item.update(w=7),
            "no_start": lambda item: item.pop("s"),
            "no_end": lambda item: item.pop("e"),
            "non_numeric_start": lambda item: item.update(s="0.5"),
            "non_numeric_end": lambda item: item.update(e="0.8"),
        }
        for variant, damage in variants.items():
            with self.subTest(variant=variant):
                damaged_payload = copy.deepcopy(source_payload)
                damage(damaged_payload["segments"][0]["words"][1])
                store = RevisionPayloadStore(self.store, damaged_payload)
                with self.assertRaises(conspect_audio.ResolveError) as raised:
                    conspect_audio.resolve(store, conspect_id, 1, section_index=0)
                self.assertEqual(raised.exception.code, "word_invalid")
                self.assertEqual(raised.exception.invalid_word_ids, ["w2"])
                self.assertIn("промежуточных слов", raised.exception.message)

    def test_intervening_word_without_id_breaks_run_but_is_not_listed(self):
        self.create_recording()
        payload = self.conspect_payload(evidence=[{"text": "x", "evidence": ["w1", "w3"]}])
        conspect_id = self.save_conspect(payload)
        source_payload = self.store.get_revision(self.rid, "transcript", 1)["payload"]
        source_payload["segments"][0]["words"][1] = {"w": "без ID", "s": 0.5, "e": 0.8}
        store = RevisionPayloadStore(self.store, source_payload)

        result = conspect_audio.resolve(store, conspect_id, 1, section_index=0)

        self.assertEqual([part["word_ids"] for part in result["parts"]], [["w1"], ["w3"]])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(result["warnings"][0]["code"], "noncontiguous_words")
        self.assertEqual(result["warnings"][0]["intervening_word_ids"], [])
        self.assertEqual(result["warnings"][0]["intervening_words"], [])

    def test_section_also_parts_are_resolved_and_clipped_separately(self):
        self.create_recording()
        payload = self.conspect_payload(
            evidence=[{"text": "x", "evidence": ["w1", "w2"], "also": [["w4", "w5"]]}])
        conspect_id = self.save_conspect(payload)
        result = conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual([(part["kind"], part["also_index"], part["word_ids"]) for part in result["parts"]],
                         [("evidence", None, ["w1", "w2"]), ("also", 0, ["w4", "w5"])])
        self.assertEqual(result["also_word_ids"], ["w4", "w5"])
        self.assertEqual(result["completeness"], "complete")
        calls = []
        built = conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                          out_dir=self.base / "clips", cut_clip=self.backend(calls))
        self.assertEqual([(item["kind"], item["also_index"], item["t1"], item["t2"])
                          for item in built["clips"]],
                         [("evidence", None, 0.10, 0.80), ("also", 0, 1.30, 2.00)])
        self.assertEqual(len(calls), 2)

    def test_section_also_missing_word_refuses_whole_place_and_no_clip(self):
        self.create_recording()
        payload = self.conspect_payload(
            evidence=[{"text": "x", "evidence": ["w1", "w2"], "also": [["w4", "nope-also"]]}])
        conspect_id = self.save_conspect(payload)
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual(raised.exception.code, "word_not_found")
        self.assertEqual(raised.exception.missing_word_ids, ["nope-also"])
        calls = []
        with self.assertRaises(conspect_audio.ResolveError):
            conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                      out_dir=self.base / "clips", cut_clip=self.backend(calls))
        self.assertEqual(calls, [])

    def test_noncontiguous_section_words_are_separate_clips_with_warning(self):
        self.create_recording()
        payload = self.conspect_payload(evidence=[{"text": "x", "evidence": ["w1", "w3", "w5"]}])
        conspect_id = self.save_conspect(payload)
        result = conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual([part["word_ids"] for part in result["parts"]], [["w1"], ["w3"], ["w5"]])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(result["warnings"][0]["intervening_word_ids"], ["w2", "w4"])
        self.assertEqual(result["warnings"][0]["part_indices"], [0, 1, 2])
        calls = []
        built = conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                          out_dir=self.base / "clips", cut_clip=self.backend(calls))
        self.assertEqual([(item["t1"], item["t2"]) for item in built["clips"]],
                         [(0.10, 0.40), (0.90, 1.20), (1.70, 2.00)])
        self.assertEqual(len(calls), 3)

    def test_clip_times_are_rounded_to_hundredths_in_parts_and_clips(self):
        words = [word("w1", "один", 0.126, 0.404), word("w2", "два", 0.504, 0.876),
                 word("w3", "три", 1.90, 2.20)]
        self.create_recording(words)
        payload = self.conspect_payload(evidence=[{"text": "x", "evidence": ["w1", "w2"]}])
        conspect_id = self.save_conspect(payload)
        built = conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                          out_dir=self.base / "clips", cut_clip=self.backend([]))
        part = built["resolved"]["parts"][0]
        self.assertEqual((part["t1"], part["t2"]), (0.126, 0.876))
        self.assertEqual((part["clip_t1"], part["clip_t2"]), (0.13, 0.88))
        self.assertEqual((built["clips"][0]["clip_t1"], built["clips"][0]["clip_t2"]), (0.13, 0.88))

    def test_clip_request_uses_own_directory_and_cleans_up(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        with conspect_audio.clip_request(self.store, conspect_id, 1, section_index=0,
                                         cut_clip=self.backend([])) as built:
            directory = Path(built["clips"][0]["path"]).parent
            self.assertTrue(directory.name.startswith("conspect-audio-request-"))
            self.assertTrue(Path(built["clips"][0]["path"]).is_file())
        self.assertFalse(directory.exists())

    def test_preview_places_marks_complete_and_incomplete_without_audio_path(self):
        self.create_recording()
        payload = self.conspect_payload(evidence=[{"text": "хороший", "evidence": ["w1", "w2"]},
                                                  {"text": "плохой", "evidence": ["w1", "nope"]}])
        conspect_id = self.save_conspect(payload)
        preview = conspect_audio.preview_places(self.store, conspect_id, 1)
        by_key = {(place["kind"], place["section_index"], place["quote_id"]): place
                  for place in preview["places"]}
        good = by_key[("section", 0, None)]
        bad = by_key[("section", 1, None)]
        quote = by_key[("quote", None, "1")]
        self.assertEqual(good["completeness"], "complete")
        self.assertEqual(bad["completeness"], "incomplete")
        self.assertEqual(bad["error"]["code"], "word_not_found")
        self.assertEqual(quote["completeness"], "complete")
        self.assertEqual((good["conspect_revision"], good["source_revision"]), (1, 1))
        dumped = json.dumps(preview, ensure_ascii=False)
        self.assertNotIn("audio_path", dumped)
        self.assertNotIn(str(self.source), dumped)

    def test_screen_hashes_once_per_request_and_rechecks_changed_audio(self):
        import core_screen
        self.create_recording()
        self.save_conspect(self.conspect_payload(), "first")
        self.save_conspect(self.conspect_payload(), "second")
        proxy = SpyStore(self.store)
        proxy.close = lambda: None
        with mock.patch("recordings.open_store", return_value=proxy), \
                mock.patch("conspect_audio._sha256", wraps=conspect_audio._sha256) as digest:
            first = core_screen.recording_conspects(self.rid)
            self.assertEqual(digest.call_count, 1)
            self.assertEqual(len(first), 2)
            self.assertTrue(all(p["completeness"] == "complete"
                                for row in first for p in row["audio_places"]))
            self.source.write_bytes(b"changed synthetic audio")
            second = core_screen.recording_conspects(self.rid)
            self.assertEqual(digest.call_count, 2)
            self.assertTrue(all(p["error"]["code"] == "audio_fingerprint_mismatch"
                                for row in second for p in row["audio_places"]))

    def test_contiguous_section_words_have_no_warning(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        result = conspect_audio.resolve(self.store, conspect_id, 1, section_index=1)
        self.assertEqual(result["warnings"], [])

    def test_missing_audio_fingerprint_is_refused_and_no_clip_is_built(self):
        self.create_recording(audio_sha=None)
        conspect_id = self.save_conspect(self.conspect_payload())
        calls = []
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                      out_dir=self.base / "clips", cut_clip=self.backend(calls))
        self.assertEqual(raised.exception.code, "audio_fingerprint_missing")
        self.assertEqual(calls, [])

    def test_audio_fingerprint_mismatch_is_refused_and_no_clip_is_built(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        self.source.write_bytes(b"replaced audio")
        calls = []
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                      out_dir=self.base / "clips", cut_clip=self.backend(calls))
        self.assertEqual(raised.exception.code, "audio_fingerprint_mismatch")
        self.assertEqual(calls, [])

    def test_missing_audio_file_is_refused(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        self.source.unlink()
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual(raised.exception.code, "audio_missing")

    def test_unavailable_audio_binding_is_refused(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        self.store.db.execute(
            "UPDATE recordings SET audio_root_id=NULL, audio_relative=NULL WHERE recording_id=?", (self.rid,))
        self.store.db.commit()
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual(raised.exception.code, "audio_unavailable")

    def test_reassigned_root_is_used_and_old_path_is_ignored(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        place_id = self.store.db.execute(
            "SELECT audio_root_id FROM recordings WHERE recording_id=?", (self.rid,)).fetchone()[0]
        moved = self.base / "moved-place"
        moved.mkdir()
        moved_audio = moved / self.source.name
        moved_audio.write_bytes(self.source.read_bytes())
        self.source.write_bytes(b"old place now holds different audio")
        self.store.db.execute("UPDATE audio_places SET path=?, path_spelling=? WHERE place_id=?",
                              (os.path.normcase(str(moved)), str(moved), place_id))
        self.store.db.commit()
        result = conspect_audio.resolve(self.store, conspect_id, 1, section_index=0)
        self.assertEqual(result["audio_root_id"], place_id)
        self.assertEqual(result["audio_path"], str(moved_audio))
        self.assertEqual(result["audio_relative"], self.source.name)
        self.assertEqual(result["audio_sha256_status"], "ok")

    def test_build_clip_section_with_fake_backend_publishes_atomically(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        calls = []
        out_dir = self.base / "clips"
        built = conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                          out_dir=out_dir, cut_clip=self.backend(calls))
        resolved = built["resolved"]
        self.assertEqual(len(calls), 1)
        src, start, stop, temp_path = calls[0]
        self.assertEqual(src, resolved["audio_path"])
        self.assertEqual((start, stop), (0.10, 1.20))
        self.assertEqual(Path(temp_path).parent, out_dir)
        self.assertTrue(Path(temp_path).name.startswith(".tmp-"))
        self.assertFalse(Path(temp_path).exists())
        self.assertEqual(len(built["clips"]), 1)
        clip = Path(built["clips"][0]["path"])
        self.assertEqual(clip.parent, out_dir)
        self.assertEqual(clip.suffix, ".mp3")
        self.assertEqual(clip.read_bytes(), b"fake-clip")
        self.assertEqual([item.name for item in out_dir.iterdir()], [clip.name])

    def test_build_clip_quote_parts_repeat_changes_nothing(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        calls = []
        out_dir = self.base / "clips"
        counts_before = self.db_counts()
        docs_before = self.doc_files_digest()
        audio_before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        first = conspect_audio.build_clip(self.store, conspect_id, 1, quote_id="1",
                                          out_dir=out_dir, cut_clip=self.backend(calls))
        second = conspect_audio.build_clip(self.store, conspect_id, 1, quote_id="1",
                                            out_dir=out_dir, cut_clip=self.backend(calls))
        self.assertEqual([(item["t1"], item["t2"]) for item in first["clips"]], [(0.10, 0.80), (1.30, 2.00)])
        self.assertEqual(len(calls), 4)
        self.assertEqual(len({call[3] for call in calls}), 4)
        first_paths = {item["path"] for item in first["clips"]}
        second_paths = {item["path"] for item in second["clips"]}
        self.assertTrue(first_paths.isdisjoint(second_paths))
        for path in first_paths | second_paths:
            self.assertEqual(Path(path).read_bytes(), b"fake-clip")
        self.assertEqual(sorted(item.name for item in out_dir.iterdir()),
                         sorted(Path(path).name for path in first_paths | second_paths))
        self.assertEqual(self.db_counts(), counts_before)
        self.assertEqual(self.doc_files_digest(), docs_before)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), audio_before)
        current = self.store.get_current(self.rid)
        self.assertEqual((current["transcript"]["revision"], current["review"]["revision"]), (1, 1))

    def test_build_clip_backend_failure_publishes_nothing(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        out_dir = self.base / "clips"
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.build_clip(self.store, conspect_id, 1, quote_id="1",
                                      out_dir=out_dir, cut_clip=self.backend([], fail=True))
        self.assertEqual(raised.exception.code, "clip_failed")
        self.assertEqual(list(out_dir.iterdir()), [])

    def test_build_clip_backend_that_writes_nothing_publishes_nothing(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        out_dir = self.base / "clips"

        def silent_backend(_src, start, _stop, _out):
            return start

        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                      out_dir=out_dir, cut_clip=silent_backend)
        self.assertEqual(raised.exception.code, "clip_failed")
        self.assertEqual(list(out_dir.iterdir()), [])

    def test_parallel_build_clip_calls_do_not_overwrite_each_other(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        out_dir = self.base / "clips"
        calls = []
        calls_lock = threading.Lock()

        def backend(src, start, stop, out):
            content = f"clip:{start:.2f}-{stop:.2f}".encode()
            Path(out).write_bytes(content)
            with calls_lock:
                calls.append((str(src), start, stop, str(out), content))
            return start

        tasks = ({"section_index": 0}, {"section_index": 1}, {"quote_id": "1"}, {"section_index": 0})
        expected = [[(0.10, 1.20)], [(1.30, 2.00)], [(0.10, 0.80), (1.30, 2.00)], [(0.10, 1.20)]]
        barrier = threading.Barrier(len(tasks))
        db_path = self.base / "state.sqlite3"

        def worker(selector):
            # Соединение sqlite одно-поточное: у каждого воркера свой store на тот же файл базы.
            with contextlib.closing(storage.open_store(db_path)) as store:
                barrier.wait(timeout=60)
                return conspect_audio.build_clip(store, conspect_id, 1, out_dir=out_dir,
                                                 cut_clip=backend, **selector)

        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futures = [pool.submit(worker, selector) for selector in tasks]
            results = [future.result(timeout=60) for future in futures]

        published = []
        for built, ranges in zip(results, expected):
            self.assertEqual([(item["t1"], item["t2"]) for item in built["clips"]], ranges)
            for item in built["clips"]:
                expected_content = f"clip:{item['t1']:.2f}-{item['t2']:.2f}".encode()
                self.assertEqual(Path(item["path"]).read_bytes(), expected_content)
                self.assertEqual(hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest(),
                                 hashlib.sha256(expected_content).hexdigest())
                published.append(item["path"])
        self.assertEqual(len(published), 5)
        self.assertEqual(len(set(published)), 5)
        self.assertEqual(len(calls), 5)
        self.assertEqual(len({call[3] for call in calls}), 5)
        self.assertEqual({Path(call[0]).name for call in calls}, {self.source.name})
        for _src, _start, _stop, temporary, _content in calls:
            self.assertEqual(Path(temporary).parent, out_dir)
            self.assertTrue(Path(temporary).name.startswith(".tmp-"))
            self.assertFalse(Path(temporary).exists())
        self.assertEqual(sorted(item.name for item in out_dir.iterdir()),
                         sorted(Path(path).name for path in published))

    def test_conspect_from_another_database_is_refused_without_reading_its_revision(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        other_dir = self.base / "other"
        other_dir.mkdir()
        other_store = storage.initialize(other_dir / "state.sqlite3", initial_display_name="Другая база")
        self.addCleanup(other_store.close)
        spy = SpyStore(other_store)
        calls = []
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.build_clip(spy, conspect_id, 1, section_index=0,
                                      out_dir=self.base / "clips", cut_clip=self.backend(calls))
        self.assertEqual(raised.exception.code, "conspect_not_found")
        self.assertEqual(spy.conspect_calls, [(conspect_id, 1)])
        self.assertEqual(spy.revision_calls, [])
        self.assertEqual(calls, [])

    def test_audio_binding_of_another_recording_is_refused_without_clip(self):
        self.create_recording()
        conspect_id = self.save_conspect(self.conspect_payload())
        other_source = self.audio_dir / "other.wav"
        other_source.write_bytes(b"other recording audio")
        layout = recordings.document_layout(other_source)
        layout["root"].mkdir()
        other_root_id, other_paths = recordings.prepare_new_layout(
            self.store, layout["root"], layout["paths"])
        other_payload = {"file": other_source.name, "duration": 3.0, "speakers": ["Спикер 1"],
                         "audio_sha256": hashlib.sha256(other_source.read_bytes()).hexdigest(),
                         "segments": [{"segment_id": "seg1", "speaker": "Спикер 1", "start": 0.0, "end": 1.0,
                                       "text": "чужое", "words": [word("x1", "чужое", 0.0, 1.0)]}]}
        other_rid = uid()
        self.store.create_recording_with_document(
            other_rid, recordings.normalize_location(other_source), other_payload, {"review": []},
            uid(), self.ctx, root_id=other_root_id, generated_at="2026-12-15T00:02:00Z",
            document_paths=other_paths, audio_path=other_source)
        recordings.materialize_recording(self.store, other_rid)
        self.store.db.execute("UPDATE recordings SET audio_relative=? WHERE recording_id=?",
                              (other_source.name, self.rid))
        self.store.db.commit()
        calls = []
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                      out_dir=self.base / "clips", cut_clip=self.backend(calls))
        self.assertEqual(raised.exception.code, "audio_fingerprint_mismatch")
        self.assertEqual(calls, [])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "нужны ffmpeg и ffprobe")
    def test_ffmpeg_clip_uses_cut_clip_rounding_to_hundredths(self):
        ffmpeg = shutil.which("ffmpeg")
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=3", "-ar", "44100", str(self.source)],
                       check=True)
        words = [word("w1", "один", 0.126, 0.40), word("w2", "два", 0.50, 0.876),
                 word("w3", "три", 1.90, 2.20)]
        self.create_recording(words)
        payload = self.conspect_payload(evidence=[{"text": "x", "evidence": ["w1", "w2"]}])
        conspect_id = self.save_conspect(payload)
        built = conspect_audio.build_clip(self.store, conspect_id, 1, section_index=0,
                                          out_dir=self.base / "clips")
        self.assertEqual((built["resolved"]["t1"], built["resolved"]["t2"]), (0.126, 0.876))
        clip = built["clips"][0]["path"]
        probe = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", clip], check=True, capture_output=True, text=True)
        duration = float(probe.stdout.strip())
        # cut_clip округляет границы до сотых: 0.13–0.88 = 0,75 с; запас — на служебные кадры mp3.
        self.assertAlmostEqual(duration, 0.75, delta=0.25)


class FakeStore:
    def __init__(self, conspect, revisions):
        self._conspect = conspect
        self._revisions = revisions
        self.revision_calls = []

    def get_conspect(self, conspect_id, revision=None):
        return copy.deepcopy(self._conspect)

    def get_revision(self, recording_id, kind, revision):
        self.revision_calls.append((recording_id, kind, revision))
        value = self._revisions.get((recording_id, kind, revision))
        if value is None:
            raise KeyError((recording_id, kind, revision))
        if isinstance(value, BaseException):
            raise value
        return {"payload": copy.deepcopy(value)}


RID = "recording-fake"


def fake_conspect(payload, source_revision=1):
    return {"conspect_id": uid(), "revision": 1, "recording_id": RID,
            "source_revision": source_revision, "payload": payload}


def fake_source(words):
    return {"audio_sha256": "0" * 64,
            "segments": [{"segment_id": "s", "speaker": "А", "words": words}]}


class ResolveOnFakeStoreTests(unittest.TestCase):
    def test_conspect_metadata_mismatch_is_refused(self):
        payload = {"recording_id": RID, "source_revision": 2,
                   "evidence": [{"text": "x", "evidence": ["w1"]}]}
        store = FakeStore(fake_conspect(payload), {})
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.resolve(store, uid(), 1, section_index=0)
        self.assertEqual(raised.exception.code, "conspect_metadata_mismatch")

    def test_missing_source_revision_never_falls_back_and_never_cuts(self):
        payload = {"recording_id": RID, "source_revision": 1,
                   "evidence": [{"text": "x", "evidence": ["w1"]}]}
        revisions = {(RID, "transcript", 1): KeyError((RID, "transcript", 1)),
                     (RID, "transcript", 2): fake_source([word("w1", "другая", 5.0, 6.0)])}
        store = FakeStore(fake_conspect(payload), revisions)
        calls = []

        def backend(src, start, stop, out):
            calls.append((src, start, stop))
            Path(out).write_bytes(b"clip")

        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.build_clip(store, uid(), 1, section_index=0,
                                      out_dir=Path(tempfile.mkdtemp(prefix="conspect-audio-fake-")),
                                      cut_clip=backend)
        self.assertEqual(raised.exception.code, "source_revision_missing")
        self.assertEqual(store.revision_calls, [(RID, "transcript", 1)])
        self.assertEqual(calls, [])

    def test_invalid_word_times_are_refused(self):
        variants = {
            "equal": word("w1", "один", 1.0, 1.0),
            "reversed": word("w1", "один", 2.0, 1.0),
            "no_start": {"word_id": "w1", "w": "один", "e": 1.0},
            "no_end": {"word_id": "w1", "w": "один", "s": 0.0},
            "text_time": word("w1", "один", "0.0", 1.0),  # type: ignore[arg-type]
            "negative": word("w1", "один", -1.0, 1.0),
            "infinite": word("w1", "один", 0.0, float("inf")),
            "bool_time": word("w1", "один", True, 1.0),  # type: ignore[arg-type]
            "no_text": {"word_id": "w1", "s": 0.0, "e": 1.0},
        }
        payload = {"recording_id": RID, "source_revision": 1,
                   "evidence": [{"text": "x", "evidence": ["w1"]}]}
        for name, bad in variants.items():
            with self.subTest(variant=name):
                store = FakeStore(fake_conspect(payload),
                                  {(RID, "transcript", 1): fake_source([bad])})
                with self.assertRaises(conspect_audio.ResolveError) as raised:
                    conspect_audio.resolve(store, uid(), 1, section_index=0)
                self.assertEqual(raised.exception.code, "word_invalid")
                self.assertEqual(raised.exception.invalid_word_ids, ["w1"])

    def test_duplicate_word_in_source_snapshot_is_refused(self):
        payload = {"recording_id": RID, "source_revision": 1,
                   "evidence": [{"text": "x", "evidence": ["w1"]}]}
        words = [word("w1", "один", 0.0, 1.0), word("w1", "дубль", 2.0, 3.0)]
        store = FakeStore(fake_conspect(payload), {(RID, "transcript", 1): fake_source(words)})
        with self.assertRaises(conspect_audio.ResolveError) as raised:
            conspect_audio.resolve(store, uid(), 1, section_index=0)
        self.assertEqual(raised.exception.code, "duplicate_word_id")
        self.assertEqual(raised.exception.duplicate_word_ids, ["w1"])


if __name__ == "__main__":
    unittest.main()
