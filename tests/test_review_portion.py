"""РАР-5.1, решение 7: необязательная порция карточек по минутам (`core.build_review_pack(minutes=…)`).

Без minutes — прежняя сборка всех открытых мест. С minutes — `priority.plan`: места по уровням в пределах минут,
пропуски от 2 с — все; следующая порция — после ответов на прежнюю и «Применить»; отчёт называет остаток по уровням,
одновременную речь без важного слова отдельно и различает карточки в пакете, показы и применённые ответы.
Данные синтетические.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import test_pack_append as base  # noqa: E402  (временная папка данных — до импорта программы)

import priority  # noqa: E402

core = base.core
review_pack = base.review_pack
six = base.six
files = base.files

SLOW = {kind: (p, 150) for kind, (p, _) in priority.ESTIMATES.items()}


def data(second_gap=False, duration="00:00:07"):
    out = base.NeutralPriority.result()
    if duration is None:
        out.pop("duration")
    else:
        out["duration"] = duration
    if second_gap:
        out["review"].append({"id": "late2", "status": "open", "t": 6.5, "t1": 6.5, "t2": 9.0, "gap": [6.5, 9.0],
                              "speaker": "Анна", "reasons": ["missed"], "text": ""})
        out["duration"] = "00:00:10"
    return out


class RecommendedMinutes(unittest.TestCase):
    def test_ten_minutes_first_hour_seven_next_rounded_not_below_five(self):
        cases = {600: 5, 1800: 5, 3600: 10, 5400: 14, 7200: 17, 10800: 24}
        for seconds, minutes in cases.items():
            self.assertEqual(priority.recommended_minutes(seconds), minutes, seconds)
        for unknown in (None, 0, -1, float("nan"), "3600", True):
            self.assertIsNone(priority.recommended_minutes(unknown), unknown)

    def test_duration_field_is_parsed(self):
        self.assertEqual(core._duration_seconds({"duration": "01:30:00"}), 5400)
        for bad in ({}, {"duration": "?"}, {"duration": "00:00:00"}, {"duration": "1:2:3:4"}):
            self.assertIsNone(core._duration_seconds(bad), bad)


class Portion(six.Case):
    def build(self, jp, **kw):
        with mock.patch.object(core, "_done_json", return_value={"json": str(jp)}):
            return core.build_review_pack("demo", **kw)

    def test_without_minutes_the_old_build_has_no_portion(self):
        with files(data(), qs=[]) as (jp, _md, _version):
            rep = self.build(jp)
            self.assertNotIn("portion", rep)
            self.assertEqual(base.ids(jp), ["late", "r3", "r2", "r4"])

    def test_partial_portion_then_next_after_answers_and_apply(self):
        with files(data(), qs=[]) as (jp, md, version), mock.patch.dict(priority.ESTIMATES, SLOW):
            rep = self.build(jp, minutes="recommended")["portion"]
            self.assertEqual((rep["minutes"], rep["recommended_minutes"], rep["first_portion"]), (5, 5, True))
            self.assertEqual(len(rep["placed"]), 2)
            self.assertEqual(rep["placed"][0], "late", "пропуск от 2 с — первым и всегда")
            self.assertEqual(base.ids(jp), rep["placed"])
            self.assertEqual(sum(rep["remaining_by_level"].values()), 2)
            self.assertEqual(rep["pack"], {"cards": 2, "open": 2, "shown": 0, "answers_applied": 0})
            self.assertIn("next", rep)
            self.assertIn("не критерий полноты", rep["note"])
            first = list(rep["placed"])

            with self.assertRaisesRegex(core.CoreError, "Прежняя порция не завершена: 2"):
                self.build(jp, minutes=5)
            review_pack.add_interaction_event(jp, first[1], version, "card_visible", "session-1")
            for aid in first:
                self.save(jp, version, aid, option=0)
            with self.assertRaisesRegex(core.CoreError, "Сначала примените"):
                self.build(jp, minutes=5)
            self.apply(jp, md)

            self.assertEqual(review_pack.manifest(jp)["portion"], {"number": 1, "minutes": 5})
            rep = self.build(jp, minutes=5)["portion"]
            self.assertEqual(review_pack.manifest(jp)["portion"], {"number": 2, "minutes": 5.0})
            import review_page
            page = review_page.answers_payload(jp)["portion"]
            self.assertEqual((page["number"], page["pack"], page["remaining_by_level"]),
                             (2, rep["pack"], rep["remaining_by_level"]))
            self.assertFalse(rep["first_portion"])
            self.assertEqual(len(rep["placed"]), 2)
            self.assertFalse(set(rep["placed"]) & set(first), "место прежней порции поставлено снова")
            self.assertEqual(base.ids(jp), first + rep["placed"])
            self.assertEqual(rep["remaining_by_level"], {"required": 0, "wanted": 0, "optional": 0})
            self.assertEqual(rep["pack"]["cards"], 4)
            self.assertEqual(rep["pack"]["shown"], 1)
            self.assertNotIn("next", rep)

    def test_long_gaps_exceed_minutes_and_pack_limit_is_reported(self):
        with files(data(second_gap=True), qs=[]) as (jp, _md, _version), \
                mock.patch.dict(priority.ESTIMATES, {k: (p, 200) for k, (p, _) in priority.ESTIMATES.items()}):
            rep = self.build(jp, minutes=5, rebuild=True)["portion"]
            self.assertEqual(rep["placed"][:2], ["late", "late2"])
            self.assertGreater(rep["overflow_seconds"], 0, rep)
            self.assertIn("Пропуски от 2 секунд берутся все", rep["overflow_note"])
        with files(data(second_gap=True), qs=[]) as (jp, _md, _version), \
                mock.patch.object(review_pack, "APPEND_LIMIT", 1):
            rep = self.build(jp, minutes=5)["portion"]
            self.assertEqual(rep["placed"], ["late"])
            self.assertEqual(rep["gaps_over_limit"], ["late2"])
            self.assertEqual(rep["over_limit"][0], "late2")
            self.assertIn("Пакет полон (1 карточек)", rep["over_limit_note"])

    def test_report_follows_saved_cards_when_a_place_changes_during_build(self):
        """Гонка: место порции не сохранилось (изменилось во время сборки) — отчёт по факту, не по плану."""
        real = review_pack.append_cards

        def lose_last(jp, cards, **kw):
            return real(jp, cards[:-1], **kw)

        with files(data(), qs=[]) as (jp, _md, _version),                 mock.patch.object(review_pack, "append_cards", side_effect=lose_last):
            rep = self.build(jp, minutes=5)["portion"]
            self.assertEqual(rep["placed"], base.ids(jp))
            self.assertEqual(len(rep["not_placed"]), 1)
            self.assertNotIn(rep["not_placed"][0], base.ids(jp))
            self.assertEqual(sum(rep["remaining_by_level"].values()), 1)

    def test_unapplied_answer_completes_the_card_and_stays_counted_in_the_pack(self):
        """TR51-2: ответ, который внести не удалось, — ответ: порция идёт дальше, место видно как открытое в пакете."""
        with files(data(), qs=[]) as (jp, md, version), mock.patch.dict(priority.ESTIMATES, SLOW):
            first = self.build(jp, minutes=5)["portion"]["placed"]
            for aid in first:
                self.save(jp, version, aid, text="")
            self.apply(jp, md)
            self.assertEqual({row["state"] for row in review_pack.answer_states(jp).values()}, {"not_applied"})
            rep = self.build(jp, minutes=5)["portion"]
            self.assertEqual(rep["pack"]["open"], 4)
            self.assertEqual(rep["remaining_by_level"], {"required": 0, "wanted": 0, "optional": 0})

    def test_rebuild_keeps_the_completion_rule(self):
        """TR51-1: пересборка порции не обходит карточки без ответа."""
        with files(data(), qs=[]) as (jp, _md, _version):
            self.build(jp, minutes=5)
            with self.assertRaisesRegex(core.CoreError, "Прежняя порция не завершена"):
                self.build(jp, minutes=5, rebuild=True)

    def test_parallel_build_cannot_extend_an_unfinished_portion(self):
        """TR51-3: другая сборка дописала карточку без ответа, пока резались клипы, — отказ под замком."""
        real = review_pack.append_cards

        def race(jp, cards, **kw):
            real(jp, [{"id": "r4", "question": "Чужая порция", "options": [six.AS_IS]}])
            return real(jp, [c for c in cards if c["id"] != "r4"], **kw)

        with files(data(), qs=[]) as (jp, _md, _version), mock.patch.dict(priority.ESTIMATES, SLOW),                 mock.patch.object(review_pack, "append_cards", side_effect=race):
            with self.assertRaisesRegex(core.CoreError, "Прежняя порция не завершена: 1"):
                self.build(jp, minutes=5)
            self.assertEqual(base.ids(jp), ["r4"])

    def test_parallel_build_with_overlapping_plan_is_refused(self):
        """TR51-7: пока резались клипы, другая сборка записала место из нашего же плана без ответа — под замком
        отказ, а не расширение незавершённой порции."""
        real_append, real_clip = review_pack.append_cards, review_pack._attach_clip
        state = {"jp": None, "raced": False}

        def append(jp, cards, **kw):
            state["jp"], state["first"] = jp, cards[0]
            return real_append(jp, cards, **kw)

        def clip(*args, **kw):
            if not state["raced"]:
                state["raced"] = True
                real_append(state["jp"], [state["first"]])
            return real_clip(*args, **kw)

        with files(data(), qs=[]) as (jp, _md, _version), mock.patch.dict(priority.ESTIMATES, SLOW),                 mock.patch.object(review_pack, "append_cards", side_effect=append),                 mock.patch.object(review_pack, "_attach_clip", side_effect=clip):
            with self.assertRaisesRegex(core.CoreError, "Прежняя порция не завершена: 1"):
                self.build(jp, minutes=5)
            self.assertEqual(len(base.ids(jp)), 1)

    def test_rebuild_after_skipped_cards_reaches_the_rest(self):
        """TR51-8: пакет полон, первая карточка с ответом осталась открытой — пересборка даёт остаток, не её же."""
        with files(data(second_gap=True), qs=[]) as (jp, md, version),                 mock.patch.object(review_pack, "APPEND_LIMIT", 1):
            self.assertEqual(self.build(jp, minutes=5)["portion"]["placed"], ["late"])
            self.save(jp, version, "late", text="")
            self.apply(jp, md)
            rep = self.build(jp, minutes=5, rebuild=True)["portion"]
            self.assertEqual(rep["placed"], ["late2"])
            self.assertEqual(rep["number"], 1)

    def test_long_gaps_stay_when_the_pack_limit_cuts_the_portion(self):
        """TR51-8: при лимите выпадают сначала прочие места, пропуски от 2 с остаются."""
        with files(data(second_gap=True), qs=[]) as (jp, _md, _version),                 mock.patch.object(review_pack, "APPEND_LIMIT", 2):
            rep = self.build(jp, minutes=5)["portion"]
            self.assertEqual(sorted(rep["placed"]), ["late", "late2"])
            self.assertFalse(rep.get("gaps_over_limit"))

    def test_new_pack_keeps_room_for_pending_contradictions(self):
        """TR51-9: новый пакет сам дописывает ожидающие противоречия — порция оставляет им место в лимите."""
        import transcript
        import vocab
        real = transcript.contradiction_pending
        with files(data(second_gap=True), qs=[]) as (jp, _md, _version),                 mock.patch.object(review_pack, "APPEND_LIMIT", 2),                 mock.patch.object(transcript, "contradiction_pending",
                                  side_effect=lambda it: it.get("id") == "r3" or real(it)):
            d = transcript.load(jp)
            places = [p for p in d["review"] if transcript.place_unresolved(p) and p["id"] != "r3"]
            chosen, info = core._portion_places(jp, d, places, vocab.priority_context(d), 5, False)
            self.assertEqual([p["id"] for p in chosen], ["late"])
            self.assertEqual(info["gaps_over_limit"], ["late2"])

    def test_overlap_without_important_word_is_counted_apart(self):
        extra = data()
        extra["review"].append({"id": "ov", "status": "open", "t": 3.0, "t1": 3.0, "t2": 3.0, "w1": 1,
                                "speaker": "Анна", "reasons": ["overlap"], "text": "та", "word_ids": ["w5"]})
        with files(extra, qs=[]) as (jp, _md, _version):
            rep = self.build(jp, minutes=5)["portion"]
            self.assertNotIn("ov", rep["placed"])
            self.assertEqual(rep["overlap_without_important_word"], 1)

    def test_refusals(self):
        with files(data(duration=None), qs=[]) as (jp, _md, _version):
            with self.assertRaisesRegex(core.CoreError, "длительность записи неизвестна"):
                self.build(jp, minutes="recommended")
            for bad in (3, "x", 0, float("inf"), True):
                with self.subTest(minutes=bad), self.assertRaisesRegex(core.CoreError, "minutes — число минут от 5"):
                    self.build(jp, minutes=bad)
            with self.assertRaisesRegex(core.CoreError, "только для нейтральных карточек"):
                self.build(jp, items=[], minutes=5)
            self.assertEqual(base.ids(jp), [])


class PortionLine(unittest.TestCase):
    CARDS = (Path(__file__).resolve().parent.parent / "cards.html").read_text(encoding="utf-8")

    def test_line_names_counters_and_is_hidden_without_portion(self):
        self.assertIn('<p class="sub" id="portion-note" hidden></p>', self.CARDS)
        self.assertIn("man.portion = s.portion", self.CARDS)
        send = self.CARDS[self.CARDS.index("const sendInteraction"):self.CARDS.index("const cardObserver")]
        self.assertIn('type === "card_visible" && man.portion', send)
        self.assertIn("reloadPortionSoon()", send)
        start = self.CARDS.index("  function portionText(")
        code = self.CARDS[start:self.CARDS.index("\n  }\n", start) + 4]
        node = shutil.which("node")
        if not node:
            self.skipTest("нет node")
        sample = {"number": 2, "minutes": 10, "remaining_by_level": {"required": 1, "wanted": 2, "optional": 3},
                  "overlap_without_important_word": 4, "pack": {"cards": 5, "open": 8, "shown": 6, "answers_applied": 7}}
        script = code + f"\nconsole.log(JSON.stringify([portionText({json.dumps(sample)}), portionText(undefined)]));"
        out = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
        line, empty = json.loads(out.stdout)
        self.assertEqual(empty, "")
        for part in ("Порция 2 на 10 мин", "обязательно 1, желательно 2, по желанию 3", "без важного слова — 4",
                     "Карточек в пакете 5 (их мест открыто 8), показано 6, применено ответов 7", "не проверка правильности"):
            self.assertIn(part, line)


if __name__ == "__main__":
    unittest.main()
