"""Н-9, PR А: тексты на карточках (слова владельца 28.11: «вписать с предупреждением», «да, писать причину»).

П3 — слово ответа на пропуск совпало с соседним словом другого говорящего: вписывается, но в предпросмотре и
отчёте «Применить» есть предупреждение. П5 — на карточке пропуска пример «Имя: слова» и запрет слов соседних
карточек. П8 — причина правки агента (note) на карточке противоречия и объяснение агенту, что делать.
Все данные синтетические.
"""
import pathlib
import unittest
from unittest import mock

import test_contradiction_card as cc
import test_pause_buttons_short_answers as six
import db_record  # noqa: E402
from test_pause_buttons_short_answers import files

core, core_apply, review_pack, transcript = six.core, six.core_apply, six.review_pack, six.transcript
CARDS = (pathlib.Path(__file__).resolve().parent.parent / "cards.html").read_text(encoding="utf-8")


def two_speakers():
    data = six.result()
    data["speakers"] = ["Анна", "Борис"]
    return data


class NeighborDupWarningTests(six.Case):
    def answer(self, text):
        with files(two_speakers()) as (jp, md, version):
            self.save(jp, version, text=text)
            rep = core_apply.apply_answers(jp, md)
            return rep, review_pack.card_order(review_pack.manifest(jp)), self.texts(jp)

    def test_other_speaker_neighbor_word_is_written_with_warning(self):
        rep, numbers, texts = self.answer("Борис: вот")
        self.assertEqual(texts.count("вот"), 2, texts)          # вписано, как прежде
        (card,) = [c for c in rep["free_text"]["cards"] if c["id"] == "r1"]
        (warn,) = card["warnings"]
        self.assertIn("последнее слово ответа «вот»", warn)
        # П1: соседнее слово — и его карточка; T366-2: человеку — номером со страницы, не id места
        self.assertIn(f"Анна, 2,00 с, карточка №{numbers['r2']}", warn)
        self.assertIn("будет вписано второй раз", warn)
        (done,) = card["warnings_done"]                          # отчёт «Применить» — итог, не прогноз
        self.assertIn("вписано второй раз", done)
        self.assertNotIn("будет", done)

    def test_same_speaker_neighbor_is_not_inserted_and_not_warned(self):
        rep, _, texts = self.answer("Анна: новое вот")
        self.assertEqual(texts.count("вот"), 1, texts)
        (card,) = [c for c in rep["free_text"]["cards"] if c["id"] == "r1"]
        self.assertNotIn("warnings", card)

    def test_different_word_gives_no_warning(self):
        rep, _, texts = self.answer("Борис: ну")
        self.assertIn("ну", texts)
        (card,) = [c for c in rep["free_text"]["cards"] if c["id"] == "r1"]
        self.assertNotIn("warnings", card)

    def test_page_shows_warnings_in_preview_and_report(self):
        self.assertIn('one.warnings.join("; ")', CARDS)
        self.assertIn("(c.warnings_done || c.warnings || []).forEach(w => action.push(", CARDS)


class GluedWordsTests(six.Case):
    """PR Б, слово владельца «Да, делить»: знак препинания без пробела между словами — граница слов."""

    def test_split(self):
        F = six.freeform if hasattr(six, "freeform") else __import__("freeform")
        cases = {"Вот.Ну": ["Вот.", "Ну"], "Вот.ну": ["Вот.", "ну"], "Ну,да": ["Ну,", "да"],
                 "Да!Нет?Ну": ["Да!", "Нет?", "Ну"], "3.5": ["3.5"], "т.е. так": ["т.е.", "так"],
                 "и т.д.": ["и", "т.д."], "ну-ка": ["ну-ка"], "Вот... Ну": ["Вот", "Ну"]}
        for text, words in cases.items():
            with self.subTest(text=text):
                self.assertEqual([w for _, ws in F.split_replies(text, ["Анна"]) for w in ws], words)

    def test_glued_neighbor_word_is_not_doubled(self):
        """Н-9: «Анна: новое.вот» на пропуск перед «вот» того же говорящего — «вот» второй раз не вписан."""
        with files() as (jp, md, version):
            self.save(jp, version, text="Анна: новое.вот")
            core_apply.apply_answers(jp, md)
            texts = self.texts(jp)
            self.assertEqual(texts.count("вот"), 1, texts)
            self.assertIn("новое.", texts)


class GapCardTextTests(unittest.TestCase):
    def test_gap_card_has_example_and_neighbor_rule(self):
        self.assertIn("«Анна: Вот. Ну»", CARDS)
        self.assertIn("слова соседних карточек сюда не пишите", CARDS)
        self.assertIn('(it.reasons || []).includes("missed")', CARDS)


class PriorityLineTests(unittest.TestCase):
    """T333-5: строка приоритета над вопросом, её нет у неприменимой карточки, она читается при озвучивании."""

    def function(self, name):
        start = CARDS.index(f"function {name}(")
        return CARDS[start:CARDS.index("\n  }\n", start)]

    def test_priority_line_text_and_speech(self):
        text = self.function("priorityText")
        self.assertIn("it.priority?.label && it.priority?.reason", text)
        self.assertIn("`Приоритет: ${it.priority.label}. ${it.priority.reason}`", text)
        speak = self.function("speak")
        self.assertLess(speak.index("priorityText(it)"), speak.index("it.question"))

    def test_priority_line_only_on_applicable_card_above_question(self):
        start = CARDS.index("const stale = cannotApply(it, a);")
        block = CARDS[start:CARDS.index("if ((it.history || []).length)", start)]
        guarded = block[block.index("if (!stale) {"):]
        self.assertLess(guarded.index('p.className = "priority"'), guarded.index('q.className = "q"'))
        self.assertNotIn("priorityText", block[:block.index("if (!stale) {")])
        self.assertIn(".priority{", CARDS)


class ContradictionReasonTests(cc.Base):
    def test_agent_note_reaches_card_and_message_explains_next_step(self):
        with files() as (jp, md, version):
            self.answer_r4(jp, md, version)
            rep = core.edit_span_files(jp, md, 3.0, 3.0, "тут", note="по смыслу фразы", by="claude")
            self.not_written(rep, "r4")
            self.assertIn("эти слова решил человек (карточка r4)", rep["text"])
            self.assertIn("не повторяйте правку", rep["text"])
            self.assertEqual(self.contradiction(jp, "r4")["proposals"][-1]["note"], "по смыслу фразы")
            accept = [o for o in self.labels(jp, "r4") if o.startswith("Принять новое")]
            self.assertEqual(len(accept), 1)
            self.assertIn("причина: по смыслу фразы", accept[0])

    def test_each_proposal_option_has_its_own_reason(self):
        """Находка (1) проверки №257: причина у каждого варианта, а не только у последнего предложения."""
        with files() as (jp, md, version):
            self.answer_r4(jp, md, version)
            core.edit_span_files(jp, md, 3.0, 3.0, "тут", note="первая причина", by="claude")
            core.edit_span_files(jp, md, 3.0, 3.0, "там", note="вторая причина", by="claude")
            accept = [o for o in self.labels(jp, "r4") if o.startswith("Принять новое")]
            self.assertEqual(len(accept), 2, accept)
            self.assertIn("«тут»", accept[0])
            self.assertIn("первая причина", accept[0])
            self.assertIn("вторая причина", accept[1])

    def test_same_proposal_with_new_reason_is_kept(self):
        """Находка (2): повтор того же текста с новой причиной сохраняет и её."""
        with files() as (jp, md, version):
            self.answer_r4(jp, md, version)
            core.edit_span_files(jp, md, 3.0, 3.0, "тут", note="первая причина", by="claude")
            again = core.edit_span_files(jp, md, 3.0, 3.0, "тут", note="уточнённая причина", by="claude")
            self.assertTrue(again["new"], again)
            notes = [p.get("note") for p in self.contradiction(jp, "r4")["proposals"]]
            self.assertEqual(notes, ["первая причина", "уточнённая причина"])
            same = core.edit_span_files(jp, md, 3.0, 3.0, "тут", note="уточнённая причина", by="claude")
            self.assertFalse(same["new"], same)

    def test_message_follows_card_state(self):
        """Находка (3): без открытого пакета не обещать, что предложение отправлено карточкой."""
        with files() as (jp, md, version):
            self.answer_r4(jp, md, version)
            with mock.patch.object(review_pack, "contradiction_cards", return_value={"r4": "pending"}):
                rep = core.edit_span_files(jp, md, 3.0, 3.0, "тут", by="claude")
            self.assertEqual(rep["card"], "pending")
            self.assertNotIn("отправлено ему карточкой", rep["text"])
            self.assertIn("открытого пакета карточек нет", rep["text"])
            with mock.patch.object(review_pack, "contradiction_cards", side_effect=OSError("диск")):
                rep = core.edit_span_files(jp, md, 3.0, 3.0, "там", by="claude")
            self.assertEqual(rep["card"], "not_replaced")
            self.assertIn("повторите ту же правку", rep["text"])

    def test_without_note_question_has_no_reason(self):
        with files() as (jp, md, version):
            self.answer_r4(jp, md, version)
            core.edit_span_files(jp, md, 3.0, 3.0, "тут", by="claude")
            self.assertNotIn("note", self.contradiction(jp, "r4")["proposals"][-1])
            self.assertFalse(any("причина:" in o for o in self.labels(jp, "r4")))
            self.assertNotIn("причина:", self.card(jp, "r4")["question"])

    def test_human_own_span_is_named_in_message(self):
        self.assertEqual(transcript._decided_by({"card": "span@12.30"}), " (своей правкой отрезка с 12,30 с)")
        self.assertEqual(transcript._decided_by({}), "")


class RefreshAfterApplyTests(unittest.TestCase):
    """PR В, слово владельца 28.11: ответ не вписался, потому что слова места изменились, — после «Применить»
    у того же места (номер тот же) новая редакция карточки с нынешними словами, без дособирания агентом."""

    def test_changed_place_gets_new_edition_with_same_id(self):
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            before = {it["id"]: it for it in review_pack.manifest(jp)["items"]}["r1"]
            transcript.edit_span(jp, md, 0.2, 0.5, "ручной текст", by="claude")
            case.save(jp, version, option=0)
            rep = core.refresh_unapplicable_cards(jp, core_apply.apply_answers(jp, md))   # как api/apply
            self.assertEqual({r["id"]: r["outcome"] for r in rep["outcomes"]}["r1"], "apply_conflict")
            self.assertEqual(rep.get("refreshed_cards"), ["r1"], rep)
            after = {it["id"]: it for it in review_pack.manifest(jp)["items"]}["r1"]
            self.assertGreater(review_pack.card_rev(after), review_pack.card_rev(before))
            self.assertNotIn("r1", review_pack.answers_state(jp)["answers"])   # ответ на прежнюю редакцию снят

    def test_place_decided_by_human_edit_is_not_reasked(self):
        """Слова места поправил сам человек: вопрос тот же, карточка не меняется, ответ остаётся у него."""
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            transcript.edit_span(jp, md, 0.2, 0.5, "ручной", by="human")
            case.save(jp, version, option=0)
            rep = core.refresh_unapplicable_cards(jp, core_apply.apply_answers(jp, md))
            self.assertEqual(rep.get("refreshed_cards"), [])
            self.assertIn("r1", review_pack.answers_state(jp)["answers"])


class ApplyPlanTests(unittest.TestCase):
    """PR В, эскиз 7: список перед «Применить» (review_page.apply_plan) — группы, «в тексте будет», без записи."""

    def plan(self, jp, md):
        import review_page
        before = transcript.load(jp)
        rows = {r["id"]: r for r in review_page.apply_plan(jp, md)["rows"]}
        self.assertEqual(transcript.load(jp), before)              # без записи
        return rows

    def test_groups_and_context(self):
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            case.save(jp, version, option=1)
            case.save(jp, version, aid="r2", kind="skip", text="пропущено")
            rows = self.plan(jp, md)
            self.assertEqual(rows["r1"]["group"], "change")
            self.assertEqual(rows["r1"]["context"], {"before": "", "center": "третье", "after": "слово"})
            self.assertEqual((rows["r2"]["group"], rows["r2"]["kind"]), ("keep", "skip"))

    def test_neighbor_changed_by_another_card_is_named(self):
        """К29-1: соседнее слово в «в тексте будет» берётся из текста до «Применить»; если его меняет другая карточка
        списка, строка называет её номер. Ответ одной карточки — без пометки; сам итог (центр строки) не менялся."""
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            case.save(jp, version, option=1)                    # r1 → «третье»
            case.save(jp, version, aid="r2", option=0)          # r2 → «новое»
            rows = self.plan(jp, md)
            self.assertEqual(rows["r1"]["near"], ["r2"])
            self.assertEqual(rows["r2"]["near"], ["r1"])
            self.assertEqual(rows["r1"]["context"], {"before": "", "center": "третье", "after": "слово"})
            self.assertEqual(rows["r2"]["context"], {"before": "тест", "center": "новое", "after": ""})
            core_apply.apply_answers(jp, md)                    # после «Применить» оба места — итог, а не «слово»/«тест»
            self.assertEqual([w["w"] for s in transcript.load(jp)["segments"] for w in s["words"]], ["третье", "новое"])
        with ao.answer_files() as (jp, md, version):
            case.save(jp, version, option=1)
            rows = self.plan(jp, md)
            self.assertNotIn("near", rows["r1"])                # соседняя карточка не меняется — оговорки нет
            case.save(jp, version, aid="r2", kind="skip", text="пропущено")
            self.assertNotIn("near", self.plan(jp, md)["r1"])   # пропуск текст не меняет

    def test_page_names_neighbor_card_in_context_line(self):
        self.assertIn("соседние слова показаны до применения", CARDS)
        self.assertIn("row.near", CARDS)

    def test_free_answer_preview_and_changed_place(self):
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            case.save(jp, version, aid="r2", text="Глеб: иное")     # не сопоставляется — место останется человеку
            row = self.plan(jp, md)["r2"]
            self.assertEqual(row["group"], "blocked")
            self.assertIn("не удалось сопоставить", row["why"])
            transcript.edit_span(jp, md, 0.2, 0.5, "ручной текст", by="claude")
            case.save(jp, version, option=0)
            self.assertEqual(self.plan(jp, md)["r1"]["group"], "refresh")

    def test_card_preview_shows_three_words_around(self):
        import review_page
        with files(two_speakers()) as (jp, md, version):
            r = review_page.preview_answer(jp, md, "r1", "Борис: ну")
            self.assertEqual(r["context"]["before"], "начало")
            self.assertEqual(r["context"]["after"], "вот дальше та")

    def test_page_has_plan_list(self):
        for needle in ('"api/plan"', "Останется как было", "Изменить ответ", "plan-list"):
            self.assertTrue(needle in CARDS, needle)


def plan_rows(jp, md):
    import review_page
    return {r["id"]: r for r in review_page.apply_plan(jp, md)["rows"]}


def outcomes(rep):
    return {r["id"]: r["outcome"] for r in rep.get("outcomes") or []}


class T257RefreshOnlyFailedTests(cc.Base):
    def test_pending_contradiction_card_is_not_rebuilt_by_refresh(self):
        """T257-1: обновление после «Применить» дописывает только карточки неудавшихся ответов. Карточка
        противоречия r4 устарела (замена не удалась), ответ человека на неё не вписан (ответ r3 на те же слова) —
        refresh по r3 её не трогает: редакция и ответ остаются; ответ r3 — в истории его новой карточки."""
        with files(two_speakers()) as (jp, md, version):
            self.answer_r4(jp, md, version)
            core.edit_span_files(jp, md, 3.0, 3.0, "тут", note="первая", by="claude")
            with mock.patch.object(review_pack, "contradiction_cards", side_effect=OSError("диск")):
                core.edit_span_files(jp, md, 3.0, 3.0, "там", note="вторая", by="claude")
            state = review_pack.answers_state(jp)
            for it in state["manifest"]["items"]:
                if it["id"] == "r3":
                    it["word_ids"] = ["w5"]
            review_pack._write_answers(jp, state)
            before = self.card(jp, "r4")
            self.choose(jp, version, "r4", "Принять новое")
            self.save(jp, version, "r3", rev=self.card(jp, "r3")["rev"], option=0)
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(outcomes(rep).get("r4"), "blocked_preflight")
            self.assertEqual(outcomes(rep).get("r3"), "apply_conflict")
            rep = core.refresh_unapplicable_cards(jp, rep)
            self.assertEqual(rep.get("refreshed_cards"), ["r3"])
            self.assertEqual(review_pack.card_rev(self.card(jp, "r4")), review_pack.card_rev(before))
            self.assertIn("r4", review_pack.answers_state(jp)["answers"])
            self.assertIn("answer", self.card(jp, "r3")["history"][-1])        # ответ r3 — в истории карточки
        self.assertIn("ваш ответ не внесён и перенесён в историю карточки", CARDS)


class T257PlanTests(unittest.TestCase):
    def test_answer_blocked_by_preflight_stays_in_plan(self):
        """T257-2: ответ, не вписанный из-за ответа другой карточки, следующее «Применить» вписывает — и список
        его показывает."""
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            state = review_pack.answers_state(jp)
            state["manifest"]["items"][1]["word_ids"] = ["w1"]
            review_pack._write_answers(jp, state)
            case.save(jp, version, option=0)
            case.save(jp, version, aid="r2", option=0)
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)),
                             {"r1": "blocked_preflight", "r2": "blocked_preflight"})
            rows = plan_rows(jp, md)
            self.assertEqual((rows["r1"]["group"], rows["r1"]["partners"]), ("blocked", ["r2"]))
            case.save(jp, version, aid="r2", kind="skip", text="пропущено")
            rows = plan_rows(jp, md)
            self.assertEqual(rows["r1"]["group"], "change")
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "applied")

    def test_new_choice_without_undo_snapshot_is_not_shown_as_kept(self):
        """T257-3: новый выбор поверх внесённого ответа без снимка отмены не внесётся — «Не впишется», а не
        «вы оставили прежнее»."""
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            case.save(jp, version, option=0)
            core_apply.apply_answers(jp, md)
            db_record.set_undo_snapshot(jp, "r1", None)      # снимок отмены — в строке решения (план Р)
            case.save(jp, version, option=1)
            row = plan_rows(jp, md)["r1"]
            self.assertEqual(row["group"], "blocked")
            self.assertEqual(row["why"], review_pack.OUTCOME_REASONS["pending_new"])
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "pending_new")

    def test_revert_checks_restore_and_shows_previous_text(self):
        """T257-6: отмена в «Изменится» — только если восстановление удастся, с прежним текстом; иначе
        «Не впишется» с той же причиной, что даст «Применить»."""
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            case.save(jp, version, option=0)
            core_apply.apply_answers(jp, md)
            case.save(jp, version, kind="revert")
            before = transcript.load(jp)
            row = plan_rows(jp, md)["r1"]
            self.assertEqual(transcript.load(jp), before)                  # проверка отмены без записи
            self.assertEqual((row["group"], row["was_now"]), ("change", "другое → тест"))
            self.assertEqual(row["context"]["center"], "тест")
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "reverted")
        with ao.answer_files() as (jp, md, version):
            case.save(jp, version, option=0)
            core_apply.apply_answers(jp, md)
            transcript.edit_span(jp, md, 0.2, 0.5, "ручное", by="claude")
            case.save(jp, version, kind="revert")
            row = plan_rows(jp, md)["r1"]
            self.assertEqual((row["group"], row["why"]), ("blocked", review_pack.UNDO_LATER_EDIT))
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "undo_conflict")


class T257InnerEdgeDupTests(six.Case):
    def test_dup_next_to_matched_edge_word_is_warned(self):
        """T257-7: «Борис: вот Анна: вот» — «Анна: вот» совпало с соседним словом и не вставлено; вставленное
        «Борис: вот» встаёт рядом с ним — слово окажется дважды: предупреждение есть."""
        with files(two_speakers()) as (jp, md, version):
            self.save(jp, version, text="Борис: вот Анна: вот")
            rep = core_apply.apply_answers(jp, md)
            self.assertEqual(self.texts(jp).count("вот"), 2)
            (card,) = [c for c in rep["free_text"]["cards"] if c["id"] == "r1"]
            (warn,) = card["warnings"]
            self.assertIn("последнее слово ответа «вот»", warn)


class T257PageTests(unittest.TestCase):
    def test_rejected_answer_is_not_reported_as_saved(self):
        """T257-4: отказ сервера проверяется раньше сбоя перечитывания списка."""
        rejected = CARDS.index("if (rejected && r.reloadFailed)")
        self.assertLess(rejected, CARDS.index("else if (r.reloadFailed) flash(it.id, RELOAD_FAILED)"))

    def test_plan_follows_transcript_and_ignores_late_answers(self):
        """T257-5: подпись списка учитывает стенограмму; прежний список скрыт на время подсчёта; запоздавший
        ответ отброшен; перед «Применить» список считается заново."""
        import review_page
        for needle in ("JSON.stringify(man.transcript_mark || null)", 'planSig = sig; planSeq++; $("plan-list").hidden = true',
                       "if (seq !== planSeq) return false;", "man.transcript_mark = s.transcript_mark"):
            self.assertIn(needle, CARDS)
        apply_at = CARDS.index('$("apply").onclick')
        self.assertLess(CARDS.index("await refreshPlanNow()", apply_at), CARDS.index("if (!confirm(", apply_at))
        self.assertIn("async function refreshPlanNow()", CARDS)
        with files() as (jp, md, version):
            mark = review_page.answers_payload(jp)["transcript_mark"]
            transcript.edit_span(jp, md, 2.5, 2.7, "иначе", by="claude")
            self.assertNotEqual(review_page.answers_payload(jp)["transcript_mark"], mark)


class T257bReplacePlanTests(unittest.TestCase):
    def test_replacement_is_planned_on_the_restored_place(self):
        """T257b-1: свой ответ поверх внесённого «Применить» вносит после снятия прежнего — список считает так же:
        «другое» снимается до «тест», «Глеб: тест» там ничего не меняет (в базе черновик возвращается, прежний
        остаётся), «третье» правит восстановленное «тест». Файлового режима больше нет (У-2б)."""
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        cases = {"Глеб: тест": ("blocked", None, "not_applied", ["другое", "слово"]),
                 "третье": ("change", "Глеб: тест → Глеб: третье", "applied", ["третье", "слово"])}
        for text, (group, was_now, outcome, words) in cases.items():
            with self.subTest(text=text), ao.answer_files() as (jp, md, version):
                case.save(jp, version, option=0)
                core_apply.apply_answers(jp, md)
                case.save(jp, version, kind="free", text=text)
                self.assertEqual(review_pack.decisions(jp)[1]["replace"], ["r1"])
                row = plan_rows(jp, md)["r1"]
                self.assertEqual((row["group"], row.get("was_now")), (group, was_now))
                if group == "blocked":
                    self.assertEqual(row["why"], review_pack.OUTCOME_REASONS["not_applied"])
                self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), outcome)
                self.assertEqual(case.words(jp), words)

    def test_refused_removal_of_previous_answer_is_blocked(self):
        """T257b-1: снять прежний ответ не удастся — «Не впишется» с причиной «Применить», а не «Изменится»."""
        import test_answer_outcomes as ao
        case = ao.AnswerOutcomeCase()
        with ao.answer_files() as (jp, md, version):
            case.save(jp, version, option=0)
            core_apply.apply_answers(jp, md)
            case.save(jp, version, option=1)
            self.assertEqual(plan_rows(jp, md)["r1"]["group"], "change")
            with mock.patch.object(transcript, "_undo_restore",
                                   return_value={"id": "r1", "conflict": "нет снимка или после ответа менялось"}):
                row = plan_rows(jp, md)["r1"]
                self.assertEqual((row["group"], row["why"]), ("blocked", review_pack.REPLACE_REFUSED.format(n=1)))
                rep = core_apply.apply_answers(jp, md)
            self.assertNotIn("r1", rep.get("replaced") or [])
            self.assertEqual(case.words(jp), ["другое", "слово"])


class T257bRefusedChoiceTests(six.Case):
    def test_refused_listen_button_is_not_shown_as_kept(self):
        """T257b-4: кнопка прослушивания, которую «Применить» не примет (слова отрезка изменились; место не
        прослушано), — «Не впишется» с причиной, а не «вы оставили прежнее»."""
        with files() as (jp, md, version):
            self.press(jp, version, six.SILENCE)
            transcript.edit_span(jp, md, 0.5, 1.05, "начала", by="human")
            row = plan_rows(jp, md)["r1"]
            self.assertEqual((row["group"], row["why"]), ("blocked", review_pack.LISTEN_STALE))
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "source_conflict")
        with files() as (jp, md, version):
            item = next(i for i in review_pack.manifest(jp)["items"] if i["id"] == "r1")
            self.save(jp, version, option=[o["label"] for o in item["options"]].index(six.SILENCE), played=False)
            row = plan_rows(jp, md)["r1"]
            self.assertEqual((row["group"], row["why"]), ("blocked", review_pack.OUTCOME_REASONS["not_heard"]))
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "not_heard")


PLAN_JS_STUBS = r'''
  const LOCAL = true, REASONS = {};
  const el = () => ({append() {}, replaceChildren() {}, setAttribute() {}, style: {}});
  global.document = {createElement: el};
  const box = {hidden: true, replaceChildren() {}};
  const $ = id => id === "plan-list" ? box : {setAttribute() {}};
  let timers = [];
  const setTimeout = (f) => { timers.push(f); return timers.length; }, clearTimeout = () => {};
  let man = {version: "v", items: [{id: "r1", t: "0:01", text: "тест"}]}, answers = {r1: {ts: "t1"}}, editing = new Set();
  const stateOf = (it, a) => a && a.ts;
  const optionPreview = () => "";
  let api;
'''


class T257bPageTests(unittest.TestCase):
    def run_js(self, body):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("для проверки JavaScript нужен Node.js")
        plan = "  let planSig = null" + CARDS.split("  let planSig = null", 1)[1].split("\n  function header()", 1)[0]
        script = PLAN_JS_STUBS + plan + "\n(async () => {" + body + "})().catch(e => { console.error(e); process.exitCode = 1; });"
        result = subprocess.run([shutil.which("node")], input=script, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_late_old_plan_is_dropped_while_new_one_waits(self):
        """T257b-3: старый запрос списка закончился в 300 мс до нового — его список не показывается."""
        self.run_js(r'''
          let release;
          api = {plan: () => new Promise(r => { release = r; }), load: async () => answers};
          const old = showPlan();
          answers = {r1: {ts: "t2"}}; schedulePlan();
          release({rows: [{id: "r1", group: "keep", kind: "kept"}]});
          if (await old !== false) throw Error("старый список принят");
          if (!box.hidden) throw Error("старый список показан");
        ''')

    def test_late_plan_does_not_replace_labels(self):
        """O373-3: метки мест для «Применить» — из последнего списка; запоздавший прежний их не подменяет."""
        self.run_js(r'''
          globalThis.planLabels = null;
          const releases = [];
          api = {plan: () => new Promise(r => releases.push(r)), load: async () => answers};
          const old = showPlan(), fresh = showPlan();
          releases[1]({rows: [], labels: {r1: 9}}); await fresh;
          releases[0]({rows: [], labels: {r1: 3}}); await old;
          if (!planLabels || planLabels.r1 !== 9) throw Error("метки запоздавшего списка: " + JSON.stringify(planLabels));
        ''')

    def test_failed_plan_is_reported_before_apply(self):
        """T257b-2: список не посчитался — refreshPlanNow говорит false, подтверждение называет, что списка нет."""
        self.run_js(r'''
          api = {plan: async () => { throw Error("сеть"); }, load: async () => answers};
          if (await refreshPlanNow() !== false) throw Error("сбой плана не замечен");
          api = {plan: async () => ({rows: []}), load: async () => { throw Error("сеть"); }};
          if (await refreshPlanNow() !== false) throw Error("сбой чтения ответов не замечен");
          api = {plan: async () => ({rows: []}), load: async () => answers};
          if (await refreshPlanNow() !== true) throw Error("пустой список — тоже посчитан");
        ''')
        apply_at = CARDS.index('$("apply").onclick')
        self.assertLess(CARDS.index("const planned = typeof refreshPlanNow", apply_at),
                        CARDS.index("if (!confirm((planned ?", apply_at))
        self.assertIn("Не удалось посчитать, что изменится: списка перед «Применить» нет.", CARDS)

    def test_old_plan_is_dropped_after_failed_answers_reload(self):
        """T257c-3: старый запрос списка идёт; перед «Применить» ответы не прочитались — поздний старый список не
        показывается."""
        self.run_js(r'''
          let release;
          api = {plan: () => new Promise(r => { release = r; }), load: async () => { throw Error("сеть"); }};
          const old = showPlan();
          if (await refreshPlanNow() !== false) throw Error("сбой чтения не замечен");
          release({rows: [{id: "r1", group: "keep", kind: "kept"}]});
          if (await old !== false) throw Error("старый список принят");
          if (!box.hidden) throw Error("старый список показан");
        ''')

    def test_confirm_names_card_refresh(self):
        """T257c-4: подтверждение говорит, что при изменившихся словах места ответ уходит в историю обновлённой
        карточки."""
        apply_at = CARDS.index('$("apply").onclick')
        confirm = CARDS[CARDS.index("if (!confirm((planned ?", apply_at):CARDS.index(")) return;", apply_at)]
        # T257d-1: обновление не обещается — в файловом режиме его нет, в базе его может не быть
        self.assertIn("если слова места изменились, карточка может обновиться — тогда ответ останется в её истории, "
                      "ответьте на неё заново.", confirm)
        self.assertNotIn("карточка обновится", CARDS)


class T257cPlanTests(six.Case):
    def test_listen_button_after_not_heard_is_in_plan(self):
        """T257c-1: после отказа not_heard повторное «Применить» пробует тот же ответ — список его показывает:
        пока место не прослушано — «Не впишется» с причиной, после прослушивания — «Изменится»."""
        with files() as (jp, md, version):
            item = next(i for i in review_pack.manifest(jp)["items"] if i["id"] == "r1")
            self.save(jp, version, option=[o["label"] for o in item["options"]].index(six.SILENCE), played=False)
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "not_heard")
            row = plan_rows(jp, md).get("r1") or {}
            self.assertEqual((row.get("group"), row.get("why")), ("blocked", review_pack.OUTCOME_REASONS["not_heard"]))
            review_pack.add_interaction_event(jp, "r1", version, "place_heard", "sessionABCD1234")
            self.assertEqual((plan_rows(jp, md).get("r1") or {}).get("group"), "change")
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "applied")

    def test_replacement_matching_restored_words_closes_place(self):
        """T257c-2: «слова верны» внесено; свой ответ «Анна: ага» совпал со словами паузы — «Применить» закроет
        место «как есть», и список показывает «Изменится», а не «Не впишется»."""
        with files(six.result(inside=True)) as (jp, md, version):
            self.save(jp, version, option=0)
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "applied")
            self.save(jp, version, text="Анна: ага")
            self.assertEqual(review_pack.decisions(jp)[1]["replace"], ["r1"])
            row = plan_rows(jp, md)["r1"]
            self.assertEqual((row["group"], row["was_now"]), ("change", "ага → ага"))
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r1"), "applied")
            self.assertEqual(self.texts(jp).count("ага"), 1)
            self.assertFalse(transcript.place_unresolved(self.place_of(jp, "r1")))


class P211ListenWordsPlanTests(six.Case):
    def test_words_confirmed_by_listening_stay_in_the_plan_line(self):
        """П2-11: у места «сбой прохода» нет word_ids; «Я прослушал: слова в стенограмме верны» слова оставляет,
        и строка «в тексте будет» показывает их, а не «∅». Показ совпадает с тем, что сделает «Применить»."""
        asr = {"id": "r5", "status": "open", "t": 3.0, "t1": 3.0, "t2": 3.2, "gap": [3.0, 3.2],
               "speaker": None, "text": "", "reasons": ["asr"],
               "asr_problem": {"model": "whisper", "state": "empty_unknown", "words_from": []}}
        with files(six.result(extra_review=[asr]), six.questions() + [{"id": "r5", "options": [six.AS_IS]}]) \
                as (jp, md, version):
            self.press(jp, version, "Я прослушал: слова в стенограмме верны", aid="r5")
            row = plan_rows(jp, md)["r5"]
            self.assertEqual(row["group"], "change")
            self.assertEqual(row["context"], {"before": "начало вот дальше", "center": "та", "after": ""})
            before = self.texts(jp)
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r5"), "applied")
            self.assertEqual(self.texts(jp), before)              # слово осталось, как показал список


def overlapped(at=2.1):
    """Место r2 «вот» (2,0–2,2) с word_ids и слово другого говорящего «угу» (at) внутри его интервала."""
    data = six.result()
    data["review"][1].update(t2=2.2)
    data["segments"].append({"start": 2.1, "end": 2.3, "label": "speaker-2", "speaker": "Борис", "text": "угу",
                             "words": [six.word("b1", "угу", at, at + 0.2)]})
    data["speakers"], data["speaker_labels"] = ["Анна", "Борис"], ["speaker-1", "speaker-2"]
    return data


class T3685PlanMatchesApplyTests(six.Case):
    """T368-5: строка «в тексте будет» совпадает с тем, что сделает «Применить», и при наложении: слово другого
    говорящего внутри места ответ не трогает — показ его не теряет. Для каждого вида ответа."""
    QS = six.questions()[:1] + [{"id": "r2", "question": "Проверьте", "recommended": 0,
                                 "options": [six.AS_IS, {"label": "«вон»", "decision": {"text": "вон"}}]}] \
        + six.questions()[2:]

    @staticmethod
    def plain(text):
        """Строка без меток «Имя: » (их ставит «стало» своего ответа) — для сверки со словами результата."""
        import re
        return re.sub(r"(?:^|(?<=\s))[А-ЯЁA-Z][а-яёa-z]+: ", "", text)

    def line(self, row):
        return self.plain(" ".join(x for x in (row["context"]["before"], row["context"]["center"],
                                               row["context"]["after"]) if x))

    def check(self, jp, md, want_center, outcome="applied"):
        row = plan_rows(jp, md)["r2"]
        self.assertEqual(row["group"], "change", row)
        self.assertEqual(self.plain(row["context"]["center"]), want_center)
        shown = self.line(row)
        self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r2"), outcome)
        result = " ".join(w["w"] for w in sorted(self.flat(jp), key=lambda w: w["s"]))
        self.assertIn(shown, result, "список перед «Применить» не совпал с результатом")

    def test_choice_with_text(self):
        with files(overlapped(), self.QS) as (jp, md, version):
            self.press(jp, version, "«вон»", aid="r2")
            self.check(jp, md, "вон угу")

    def test_as_is(self):
        with files(overlapped(), self.QS) as (jp, md, version):
            self.press(jp, version, "Оставить как есть", aid="r2")
            self.check(jp, md, "вот угу")

    def test_free_text(self):
        with files(overlapped(), self.QS) as (jp, md, version):
            self.save(jp, version, aid="r2", text="вон")
            self.check(jp, md, "вон угу")

    def test_free_text_whose_result_window_holds_the_other_word(self):
        """O368-1: слово другого говорящего в окне «стало» своего ответа (2,03 с) уже в нём — второй раз не
        показывается ни в списке, ни в предпросмотре карточки."""
        import review_page
        with files(overlapped(at=2.03), self.QS) as (jp, md, version):
            preview = review_page.preview_answer(jp, md, "r2", "вон")["context"]
            self.assertEqual(self.plain(preview["center"]), "вон угу")
            self.save(jp, version, aid="r2", text="вон")
            self.check(jp, md, "вон угу")

    def test_undo(self):
        with files(overlapped(), self.QS) as (jp, md, version):
            self.press(jp, version, "«вон»", aid="r2")
            self.assertEqual(outcomes(core_apply.apply_answers(jp, md)).get("r2"), "applied")
            self.save(jp, version, aid="r2", kind="revert")
            self.check(jp, md, "вот угу", outcome="reverted")


if __name__ == "__main__":
    unittest.main()
