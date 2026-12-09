"""Проверка мест слияния групп голосов на синтетической записи."""
import unittest
from unittest import mock

import test_voices_audit_d_check as fixture

import core
import db_record  # noqa: E402
import review_answers
import review_pack
import settings
import transcript
import worker


class MergedVoiceReviewTests(unittest.TestCase):
    def test_worker_passes_only_the_original_intervals_of_the_absorbed_group(self):
        out = fixture.run_main(None)
        self.addCleanup(out.cleanup)

        self.assertEqual(out.captured["voice_ctx"]["merged_voice_spans"], {"Анна": [(20.0, 30.0)]})
        self.assertEqual([turn["label"] for turn in out.captured["turns"]],
                         ["Спикер 1", "Спикер 1", "Спикер 3", "Спикер 1"])

    def test_only_words_inside_the_absorbed_group_with_its_current_name_open_review(self):
        earlier = {"w": "раньше", "s": 19.9, "e": 20.1, "spk": "Анна", "margin": 0.9}
        merged = {"w": "внутри", "s": 25.0, "e": 25.4, "spk": "Анна", "margin": 0.02, "agree": False}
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
        self.assertTrue(all("merged_voice" not in word for seg in segments for word in seg["words"]))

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
                    source = {**word, "spk": seg["speaker"], "margin": 0.02 if 20.0 <= word["s"] < 21.0 else 0.9}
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
                        transcript, data, data["review"][0], {**question, "note": override}, None)
                    self.assertEqual(custom["answer_mode"], "speaker")
                    self.assertEqual(custom["note"], expected_note)

            mixed, _ = review_pack._card(
                transcript, data, {**data["review"][0], "reasons": ["asr", "voice"]},
                {"question": "Какие слова произнесены?",
                 "options": [{"label": "Оставить как есть", "decision": {}}]}, None)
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
                jl, db_record.answers_for(jl, [reply("Борис говорит здесь только слово")]), "local", trusted_actor="human")
            core.apply_answers(job)
            self.assertEqual(read_words(), before)
            [pending] = transcript.load(jl)["review"]
            self.assertEqual(pending["status"], "human")

            review_answers.add_answers(jl, db_record.answers_for(jl, [reply("Борис")]), "local", trusted_actor="human")
            core.apply_answers(job)
            after = read_words()
            self.assertEqual([(t, word) for _, t, word in after], [(t, word) for _, t, word in before])
            self.assertEqual([(t, speaker) for (speaker, t, _), (previous, _, _) in zip(after, before)
                              if speaker != previous],
                             [(t, "Борис") for _, t, _ in before if 20.0 <= t < 21.0])


    def test_confident_join_does_not_create_voice_review(self):
        strong = fixture.np.array([0.95, 0.0, (1 - 0.95 ** 2) ** 0.5])
        with mock.patch.dict(fixture.CLUSTER_VEC, {"S1": strong}):
            out = fixture.run_main(None)
        self.addCleanup(out.cleanup)
        self.assertAlmostEqual(out.captured["quality"]["match"]["Спикер 2"]["sim"], 0.95)
        spans = out.captured["voice_ctx"]["merged_voice_spans"]
        self.assertEqual(spans, {"Анна": [(20.0, 30.0)]})
        source = [{"w": "слово", "s": start, "e": start + 0.4, "spk": "Анна", "margin": 0.9}
                  for start in range(20, 30)]
        source[-1]["agree"] = False
        segments = [{"speaker": "Анна", "words": [{**w, "_flags_src": w} for w in source]}]

        items, _, _ = worker._review_places(
            source, segments, [], None, {"review_missed": False}, {},
            {"whisper": [], "other": []}, {}, merged_voice_spans=spans)

        [item] = items
        self.assertEqual((item["reasons"], item["t1"]), (["asr"], 29))
        self.assertNotIn("merged_voice", item)

    def test_merge_adds_no_places_beyond_ordinary_voice_doubts(self):
        """L326-1 (решение 6 РАР-5.1, вариант А): объединение групп не создаёт мест. И при сильном (0,95), и при
        пограничном (0,51) сходстве группы, и при двух поглощённых интервалах одного имени места те же, что без
        объединения: отметка лишь дополняет места пословного сомнения в голосе примечанием."""
        def review(spans, margins):
            source = [{"w": f"слово{k}", "s": 20.0 + k, "e": 20.4 + k, "spk": "Анна", "margin": m}
                      for k, m in enumerate(margins)]
            segments = [{"speaker": "Анна", "words": [{**w, "_flags_src": w} for w in source]}]
            items, _, _ = worker._review_places(
                source, segments, [], None, {"review_missed": False}, {},
                {"whisper": [], "other": []}, {}, merged_voice_spans=spans)
            return items

        margins = [0.9, 0.9, 0.01, 0.9, 0.9, 0.9, 0.9, 0.02, 0.9, 0.9]
        for sim in (0.95, 0.51):
            with self.subTest(sim=sim):
                vec = fixture.np.array([sim, 0.0, (1 - sim ** 2) ** 0.5])
                with mock.patch.dict(fixture.CLUSTER_VEC, {"S1": vec}):
                    out = fixture.run_main(None)
                self.addCleanup(out.cleanup)
                self.assertAlmostEqual(out.captured["quality"]["match"]["Спикер 2"]["sim"], sim)
                spans = out.captured["voice_ctx"]["merged_voice_spans"]
                self.assertEqual(spans, {"Анна": [(20.0, 30.0)]})
                plain, merged = review(None, margins), review(spans, margins)
                self.assertEqual(len(merged), 2)
                # place_uid — случайный код появления места (блок Р): у двух сборок разный
                self.assertEqual([{k: v for k, v in it.items() if k not in ("merged_voice", "note", "place_uid")}
                                  for it in merged], [{k: v for k, v in it.items() if k != "place_uid"} for it in plain])
                self.assertTrue(all(it["merged_voice"] for it in merged))
                self.assertEqual(review(spans, [0.9] * 10), [], "уверенные слова группы ушли в разбор")
        two = {"Анна": [(20.0, 23.0), (26.0, 30.0)]}
        plain, merged = review(None, margins), review(two, margins)
        self.assertEqual([it["t1"] for it in merged], [it["t1"] for it in plain])
        self.assertEqual([bool(it.get("merged_voice")) for it in merged], [True, True])

    def test_context_does_not_split_a_card_across_original_intervals(self):
        def review(spans):
            source = [{"w": word, "s": start, "e": end, "spk": "Анна", "margin": margin}
                      for word, start, end, margin in (
                          ("одно", 0.8, 1.1, 0.02), ("между", 1.3, 1.6, 0.9), ("другое", 1.8, 2.1, 0.02))]
            segments = [{"speaker": "Анна", "words": [{**w, "_flags_src": w} for w in source]}]
            items, _, _ = worker._review_places(
                source, segments, [], None, {"review_missed": False}, {},
                {"whisper": [], "other": []}, {}, merged_voice_spans=spans)
            return items

        [original] = review(None)
        [annotated] = review({"Анна": [(0.8, 1.1), (1.8, 2.1)]})
        self.assertTrue(annotated.pop("merged_voice"))
        self.assertIn("объединённой", annotated.pop("note"))
        annotated.pop("place_uid")           # случайный код появления места (блок Р)
        original.pop("place_uid")
        self.assertEqual(annotated, original)
        [same] = review({"Анна": [(0.8, 1.1)]})
        same.pop("place_uid")
        self.assertEqual(same, original)
