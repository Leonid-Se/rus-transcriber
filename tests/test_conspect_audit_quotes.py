"""Регрессии связывания и повторной сборки цитат конспекта."""
import unittest

import conspect


def recording(*words):
    return {
        "recording_id": "rec",
        "source_revision": 1,
        "segments": [{
            "speaker": "Спикер 1",
            "start": 0.0,
            "end": float(len(words)),
            "text": " ".join(words),
            "words": [{"w": word, "word_id": f"w{i}", "s": float(i), "e": float(i + 1)}
                      for i, word in enumerate(words)],
        }],
    }


class ConspectAuditQuotesTests(unittest.TestCase):
    def test_punctuation_correction_updates_text_and_change_report(self):
        for policy in (False, True):
            with self.subTest(policy=policy):
                data = recording("Казнить,", "нельзя", "помиловать")
                obj, linked = conspect.link("«Казнить, нельзя помиловать»", data, labels=policy)
                self.assertEqual(linked["linked"], 1)
                if policy:
                    obj["quote_policy"] = 1
                words = data["segments"][0]["words"]
                words[0]["w"], words[1]["w"] = "Казнить", "нельзя,"
                data["source_revision"] = 2
                md, report = conspect.render(obj, data)
                self.assertIn("«Казнить нельзя, помиловать»", md)
                self.assertEqual(report["changed_since_link"], 1)
                self.assertEqual(len(report["changed_since_last"]), 1)

    def test_short_quotes_are_checked_and_overlong_quotes_are_marked(self):
        long_quote = "я" * 501
        data = recording("Нет")
        obj, linked = conspect.link(f"«Да», «Нет», «{long_quote}».", data)
        self.assertEqual(linked["linked"], 1)
        self.assertEqual(linked["unlinked"], ["Да", long_quote])
        md, report = conspect.render(obj, data)
        self.assertIn("«Нет»", md)
        self.assertNotIn("«Да»", md)
        self.assertNotIn(f"«{long_quote}»", md)
        self.assertEqual(report["unlinked_unchecked"], 2)

    def test_numbered_speaker_label_follows_current_speaker(self):
        data = recording("решили", "перенести")
        obj, linked = conspect.link("Итог: Спикер 1: «решили перенести»", data)
        self.assertEqual(linked["linked"], 1)
        data["segments"][0]["speaker"] = "Анна"
        data["source_revision"] = 2
        md, report = conspect.render(obj, data)
        self.assertIn("Итог: Анна: «решили перенести»", md)
        self.assertEqual(report["speaker_changed"][0]["now"], "Анна")
