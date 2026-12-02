"""Проверка мест слияния групп голосов на синтетической записи."""
import unittest
from unittest import mock

import test_voices_audit_d_check as fixture

import core
import review_answers
import review_pack
import settings
import transcript
import worker
import words


class MergedVoiceReviewTests(unittest.TestCase):
    def test_worker_passes_only_the_original_intervals_of_the_absorbed_group(self):
        out = fixture.run_main(None)
        self.addCleanup(out.cleanup)

        self.assertEqual(out.captured["voice_ctx"]["merged_voice_spans"], {"Анна": [(20.0, 30.0)]})
        self.assertEqual([turn["label"] for turn in out.captured["turns"]],
                         ["Спикер 1", "Спикер 1", "Спикер 3", "Спикер 1"])

    def test_only_words_inside_the_absorbed_group_with_its_current_name_open_review(self):
        earlier = {"w": "раньше", "s": 19.9, "e": 20.1, "spk": "Анна", "margin": 0.9}
        merged = {"w": "внутри", "s": 25.0, "e": 25.4, "spk": "Анна", "margin": 0.9, "agree": False}
        later = {"w": "позже", "s": 29.9, "e": 30.1, "spk": "Анна", "margin": 0.9}
        other = {"w": "другой", "s": 25.1, "e": 25.5, "spk": "Борис", "margin": 0.9}
        words = [earlier, merged, other, later]

        def segment(name, *source):
            return {"speaker": name, "words": [{**word, "_flags_src": word} for word in source]}

        segments = [segment("Анна", earlier, merged, later), segment("Борис", other)]
        items, _, _ = worker._review_places(
            words, segments, [], None, {"review_missed": False}, {},
            {"whisper": [], "other": []}, {}, merged_voice_spans={"Анна": [(20.0, 30.0), (22.0, 24.0)]})

        [item] = items
        self.assertEqual((item["speaker"], item["text"], item["t1"]), ("Анна", "внутри", 25.0))
        self.assertEqual(item["reasons"], ["asr", "voice"])
        self.assertIn("объединённой", item["note"])
        self.assertEqual([word["spk"] for word in words], ["Анна", "Анна", "Борис", "Анна"])
        self.assertTrue(all("merged_voice_cluster" not in word for seg in segments for word in seg["words"]))

    def test_detected_interval_opens_a_listenable_card(self):
        out = fixture.run_main(None)
        self.addCleanup(out.cleanup)
        jl = out.status["json"]
        job = "recording:" + out.status["recording_id"]
        with mock.patch.object(settings.paths, "STATE_DB", out.db):
            data = transcript.load(jl)
            words = []
            for seg in data["segments"]:
                for word in seg["words"]:
                    source = {**word, "spk": seg["speaker"], "margin": 0.9}
                    word["_flags_src"] = source
                    words.append(source)
            data["review"], _, _ = worker._review_places(
                words, data["segments"], [], None, {"review_missed": False}, {},
                {"whisper": [], "other": []}, {}, merged_voice_spans=out.captured["voice_ctx"]["merged_voice_spans"])
            transcript.save(data, jl)

            [place] = core.review_items(job, reasons="voice")["items"]
            self.assertEqual((place["t"], place["speaker"]), ("00:00:20", "Анна"))
            self.assertIn("объединённой", place["note"])

            def synthetic_clip(_source, start, _end, target):
                target.write_bytes(b"synthetic clip")
                return start

            with mock.patch.object(review_pack, "cut_clip", side_effect=synthetic_clip) as cut:
                core.build_review_pack(job)
            manifest = review_pack.manifest(jl)
            [card] = manifest["items"]
            self.assertEqual(card["t1"], 20.0)
            self.assertTrue(card["clip"])
            self.assertIsNone(card["recommended"])
            cut.assert_called_once()
            self.assertEqual(card["answer_mode"], "speaker")
            self.assertIn("Кто говорит", card["question"])
            self.assertIn("объединённой", card["note"])

            question = {"question": "Укажите говорящего",
                        "options": [{"label": "Оставить как есть", "decision": {}}]}
            for override, expected_note in ((None, card["note"]), ("", card["note"]),
                                            ("Уточнение", "Уточнение")):
                with self.subTest(note=override):
                    custom, _ = review_pack._card(
                        transcript, data, data["review"][0], {**question, "note": override})
                    self.assertEqual(custom["answer_mode"], "speaker")
                    self.assertEqual(custom["note"], expected_note)

            mixed, _ = review_pack._card(
                transcript, data, {**data["review"][0], "reasons": ["asr", "voice"]},
                {"question": "Какие слова произнесены?", "options": [{"label": "Оставить как есть", "decision": {}}]})
            self.assertNotIn("answer_mode", mixed)
            self.assertEqual(mixed["question"], "Какие слова произнесены?")
            self.assertEqual(mixed["note"], card["note"])

            def reply(text):
                return {"id": card["id"], "version": manifest["version"], "text": text}

            def read_words():
                return [(seg["speaker"], word["s"], word["w"])
                        for seg in transcript.load(jl)["segments"] for word in seg["words"]]

            before = read_words()
            review_answers.add_answers(
                jl, [reply("Борис говорит здесь только слово")], "local", trusted_actor="human")
            core.apply_answers(job)
            self.assertEqual(read_words(), before)
            [pending] = transcript.load(jl)["review"]
            self.assertEqual(pending["status"], "human")

            review_answers.add_answers(jl, [reply("Борис")], "local", trusted_actor="human")
            core.apply_answers(job)
            after = read_words()
            self.assertEqual([(t, word) for _, t, word in after], [(t, word) for _, t, word in before])
            self.assertEqual([(t, speaker) for (speaker, t, _), (previous, _, _) in zip(after, before)
                              if speaker != previous],
                             [(t, "Борис") for _, t, _ in before if 20.0 <= t < 30.0])


    def test_adjacent_original_intervals_do_not_absorb_the_word_between_them(self):
        layout = [(0.8, 1.1, ["voice"], 0), (1.3, 1.6, [], None), (1.8, 2.1, ["voice"], 1)]
        source = [{"w": word, "s": start, "e": end, "flags": flags, "merged_voice_cluster": interval}
                  for word, (start, end, flags, interval) in zip(("одно", "между", "другое"), layout)]
        places = words.review_items([{"speaker": "Анна", "words": source}])
        self.assertEqual([(place["w1"], place["w2"], place["text"]) for place in places],
                         [(0, 1, "одно"), (2, 3, "другое")])

    def test_long_interval_is_split_without_omitting_marked_words(self):
        source = [{"w": "слово", "s": start, "e": start + 0.4,
                   "flags": ["voice"], "merged_voice_cluster": 0} for start in range(32)]
        places = words.review_items([{"speaker": "Анна", "words": source}])
        self.assertEqual([(place["w1"], place["w2"]) for place in places], [(0, 15), (15, 30), (30, 32)])
        self.assertTrue(all("объединённой" in place["note"] for place in places))
