"""Конспект агента: непроверенная цитата не стоит в «» ни в файле, ни на экране (O263-1, O263-4). Синтетика.

O263-1: цитата из слов нерешённого места разбора печатается, как у свёртки «по одной», без кавычек с пометкой
«(по распознаванию, не проверено, ЧЧ:ММ:СС)»; ответ conspect_link называет её в review_unchecked.
O263-4: цитата, которую link не связал (составная, не найдена, имя не из стенограммы), печатается без кавычек
с пометкой «(не сверено со стенограммой)»; число — unlinked_unchecked. То же у конспекта, сохранённого до правки
(в его данных новых ключей нет): пометки появляются при следующей сборке, данные не переносятся.
"""
import copy
import json
import tempfile
import unittest
from pathlib import Path

import test_overlap_unmeasured as overlap  # первым: задаёт временную папку данных до импорта программы

import conspect  # noqa: E402
import db_record as DB  # noqa: E402  (У-2б: запись — в базе, не файлом без базы)
import core_screen  # noqa: E402
import quotes  # noqa: E402
import transcript  # noqa: E402

MARK = "по распознаванию, не проверено"
UNCHECKED = "не сверено со стенограммой"
TEXT = "Итог: Спикер 1: «тета йота каппа»."          # w7–w9, с 5,6 с; фраза одна на запись
OPEN_THETA = {"id": "r1", "status": "open", "word_ids": ["w7"], "t1": 5.6, "t2": 5.9}
OPEN_ELSEWHERE = {"id": "r2", "status": "open", "word_ids": ["w20"], "t1": 16.0, "t2": 16.3}


def data_with(review):
    data = overlap.agent_data(spans=None)                # без отрезков наложений: мешают только места разбора
    data["review"] = copy.deepcopy(review)
    return data


class AgentConspectMarksTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.jp = None

    def put(self, data):
        """Стенограмма `data` — запись в базе теста: первая — новой записью, следующие — новой ревизией."""
        if self.jp is None:
            plain = {k: v for k, v in data.items() if k not in ("recording_id", "source_revision")}
            self.jp, _, _ = DB.new_record(self, plain, self.dir.name, "demo")
        else:
            DB.put(self.jp, data)

    def save(self, data, text=TEXT):
        self.put(data)
        report = conspect.save_linked(self.jp, "агент", text)
        return report, Path(report["conspect_md"]).read_text(encoding="utf-8")

    def screen(self, data):
        payload = json.loads(conspect.path_for(self.jp, "агент")[0].read_text(encoding="utf-8"))
        # экран читает стенограмму записи из базы (ID записи и ревизия — её, а не синтетических данных)
        _, sections = core_screen._conspect_screen_text(payload, lambda: transcript.load(self.jp))
        return "\n\n".join(item["text"] for item in sections)

    # ---------- O263-1 ----------
    def test_o263_1_open_place_drops_the_quotes_in_the_file_and_on_the_screen(self):
        data = data_with([OPEN_THETA])
        report, md = self.save(data)
        self.assertEqual(report["linked"], 1)
        self.assertIn(f"Спикер 1: тета йота каппа ({MARK}, 00:00:05)", md)
        self.assertNotIn("«тета", md)
        self.assertEqual(report["review_unchecked"], ["1"])
        self.assertNotIn("overlap_unchecked", report)           # причина — место разбора, не наложение
        self.assertEqual(quotes.check(md, data)["summary"]["verbatim"], 0)
        shown = self.screen(data)
        self.assertIn(f"Спикер 1: тета йота каппа ({MARK}, 00:00:05)", shown)
        self.assertNotIn("«тета", shown)
        self.assertIn(shown, md)

    def test_o263_1_quotes_come_back_when_the_place_is_resolved(self):
        data = data_with([OPEN_THETA])
        self.save(data)
        data["review"][0]["status"] = "resolved"
        self.put(data)
        again = conspect.rerender(self.jp, "агент")["агент"]
        md = Path(again["conspect_md"]).read_text(encoding="utf-8")
        self.assertIn("Спикер 1: «тета йота каппа»", md)
        self.assertNotIn(MARK, md)
        self.assertNotIn("review_unchecked", again)
        self.assertIn("Спикер 1: «тета йота каппа»", self.screen(data))

    def test_o263_1_rerender_reports_review_unchecked(self):
        data = data_with([OPEN_THETA])
        self.save(data)
        again = conspect.rerender(self.jp, "агент")["агент"]
        self.assertEqual(again["review_unchecked"], ["1"])

    def test_o263_1_place_elsewhere_keeps_the_quote(self):
        report, md = self.save(data_with([OPEN_ELSEWHERE]))
        self.assertIn("Спикер 1: «тета йота каппа»", md)
        self.assertNotIn("review_unchecked", report)
        self.assertNotIn(MARK, md)

    # ---------- O263-4 ----------
    def test_o263_4_unlinked_quotes_are_marked_in_the_file_and_on_the_screen(self):
        data = data_with([])
        text = "Итог: Спикер 1: «альфа … гамма», потом «нет такого слова» и Борис: «альфа бета гамма»."
        report, md = self.save(data, text)
        self.assertEqual((report["linked"], len(report["unlinked"])), (0, 3))
        expected = (f"Итог: Спикер 1: альфа … гамма ({UNCHECKED}), потом нет такого слова ({UNCHECKED}) "
                    f"и Борис: альфа бета гамма ({UNCHECKED}).")
        self.assertIn(expected, md)
        self.assertNotIn("«", md)
        self.assertEqual(report["unlinked_unchecked"], 3)
        self.assertEqual(quotes.check(md, data)["summary"]["verbatim"], 0)
        shown = self.screen(data)
        self.assertIn(expected, shown)
        self.assertIn(shown, md)
        self.assertEqual(conspect.rerender(self.jp, "агент")["агент"]["unlinked_unchecked"], 3)

    def test_t284s_1_unlinked_nested_quote_leaves_no_quotation_marks(self):
        data = data_with([])
        text = "Итог: Анна: «Он сказал «тета йота каппа» вчера»."
        report, md = self.save(data, text)
        expected = f"Итог: Анна: Он сказал тета йота каппа вчера ({UNCHECKED})."
        self.assertEqual(report["unlinked_unchecked"], 1)
        self.assertIn(expected, md)
        self.assertIn(expected, self.screen(data))
        self.assertEqual(quotes.check(md, data)["summary"]["verbatim"], 0)

    def test_o263_4_linked_and_unlinked_together(self):
        report, md = self.save(data_with([]), "Итог: Спикер 1: «тета йота каппа», а «нет такого слова».")
        self.assertIn(f"Спикер 1: «тета йота каппа», а нет такого слова ({UNCHECKED}).", md)
        self.assertEqual(report["unlinked_unchecked"], 1)
        self.assertNotIn("review_unchecked", report)

    def test_o263_4_conspect_saved_before_the_change_is_marked_on_the_next_build(self):
        # данные конспекта агента в том виде, в каком их писала программа до правки: несвязанная цитата — в шаблоне
        # как написана, ключей unlinked/unlinked_count нет
        data = data_with([OPEN_THETA])
        quote = {"parts": [{"t1": 5.6, "t2": 7.5, "word_ids": ["w7", "w8", "w9"]}], "author": "тета йота каппа",
                 "speaker": "Спикер 1", "base": "тета йота каппа", "base_speaker": "Спикер 1",
                 "last": "тета йота каппа", "last_speaker": "Спикер 1"}
        old = {"version": 2, "template": "Итог: {{q:1}}, потом «нет такого слова», «да».", "quotes": {"1": quote},
               "recording_id": "rec", "source_revision": 1, "analysis_revision": None, "name": "агент"}
        kept = copy.deepcopy(old)
        md, rep = conspect.render(old, data, update_last=False)
        self.assertIn(f"Итог: Спикер 1: тета йота каппа ({MARK}, 00:00:05), потом нет такого слова ({UNCHECKED}), "
                      f"да ({UNCHECKED}).", md)
        self.assertEqual((rep["review_unchecked"], rep["unlinked_unchecked"]), (["1"], 2))
        self.assertEqual(old, kept)                         # данные не переписываются: шаблон и цитаты как были
        _, sections = core_screen._conspect_screen_text(old, lambda: data)
        shown = "\n\n".join(item["text"] for item in sections)
        self.assertIn(f"потом нет такого слова ({UNCHECKED})", shown)
        self.assertNotIn("«нет", shown)
        self.assertEqual(conspect.render(copy.deepcopy(old), data, update_last=False)[0], md)   # сборка устойчива

    def test_o263_4_one_by_one_conspect_keeps_its_own_marks(self):
        # свёртка «по одной» (quote_policy 1) свои несвязанные цитаты помечает слотами; новая пометка её не касается
        obj = {"version": 2, "template": "Итог: {{u:1}}.", "quotes": {}, "quote_policy": 1, "unlinked_count": 1,
               "unlinked": [{"id": "1", "quote": "нет такого", "why": "none", "at": [0, 0]}],
               "recording_id": "rec", "source_revision": 1, "analysis_revision": None, "provenance": "model"}
        md, rep = conspect.render(obj, data_with([]), update_last=False)
        self.assertIn("Итог: нет такого (не найдено в стенограмме).", md)
        self.assertNotIn(UNCHECKED, md)
        self.assertNotIn("unlinked_unchecked", rep)

    def test_documents_name_the_marks_and_keys(self):
        import server
        readme = (Path(__file__).resolve().parent.parent / "docs" / "guide-usage.md").read_text(encoding="utf-8")
        for text in (server.conspect_link.__doc__, readme):
            self.assertIn(UNCHECKED, text)
            self.assertIn("review_unchecked", text)
            self.assertIn("unlinked_unchecked", text)
        self.assertNotIn("остаётся в файле в «» как написана", readme)
        self.assertEqual(conspect.UNLINKED_UNCHECKED, UNCHECKED)


if __name__ == "__main__":
    unittest.main()
