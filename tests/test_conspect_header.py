"""Шапка свёрток и конспектов (РАР-7, 7.6а): событие, дата, кто составил, версия стенограммы, разобрано N из M."""
import os
import tempfile
import unittest
from pathlib import Path

import conspect


def data(**extra):
    return {"recording_id": "r1", "source_revision": 3,
            "segments": [{"speaker": "Спикер 1", "words": [{"word_id": "w1", "w": "да", "s": 1.0}]}],
            "review": [{"id": "a", "status": "resolved"}, {"id": "b", "status": "open"},
                       {"id": "c", "status": "human"}], **extra}


def model_obj(**extra):
    return {"template": "Текст.", "quotes": {}, "recording_id": "r1", "analysis_revision": 3,
            "quote_policy": 1, "unlinked": [], "speaker_labels": [{"label": "Участник 1", "word_ids": ["w1"]}],
            **extra}


def agent_obj(**extra):
    return {"template": "Текст агента.", "quotes": {}, "recording_id": "r1", "analysis_revision": 3, **extra}


class HeaderTests(unittest.TestCase):
    def test_model_header(self):
        md, _ = conspect.render(model_obj(), data(title="Планёрка", recorded_at="2026-11-20T10:00:00"))
        self.assertIn("Событие: Планёрка\nДата записи: 2026-11-20\nСоставлен: моделью OpenAI через OpenCode\n", md)
        self.assertIn("Стенограмма: версия 3\nМеста разбора: разобрано 1 из 3\n", md)
        self.assertEqual(md.count("Создан моделью"), 1)
        self.assertTrue(md.startswith("# Конспект\n\nСоздан моделью"))
        self.assertTrue(md.endswith("Текст."))

    def test_agent_header_has_no_model_wording(self):
        md, _ = conspect.render(agent_obj(), data(title="Планёрка", recorded_at="2026-11-20"))
        self.assertTrue(md.startswith(conspect.INFO_MARK + "\nСобытие: Планёрка\n"))
        self.assertIn("Составлен: ИИ-агентом\n", md)
        self.assertNotIn("OpenAI", md)
        self.assertTrue(md.endswith("Текст агента."))

    def test_event_falls_back_to_audio_name_and_file_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "встреча.mp3"
            audio.write_bytes(b"x")
            os.utime(audio, (1_700_000_000, 1_700_000_000))
            md, _ = conspect.render(agent_obj(), data(file=str(audio)))
        self.assertIn("Событие: встреча.mp3\nДата файла аудио: 2023-11-1", md)
        self.assertNotIn(tmp, md)

    def test_date_unknown(self):
        md, _ = conspect.render(agent_obj(), data(file=str(Path(tempfile.gettempdir()) / "нет-такого-файла.mp3")))
        self.assertIn("Дата записи: не установлена", md)

    def test_no_places(self):
        md, _ = conspect.render(agent_obj(), data(review=[]))
        self.assertIn("Места разбора: мест разбора нет", md)

    def test_rebuild_after_transcript_change(self):
        obj = agent_obj(assembly_revision=2)
        md, _ = conspect.render(obj, data())
        self.assertIn("Стенограмма: собрана по версии стенограммы 2, сейчас 3: изменено цитат 0, у говорящих 0", md)
        md2, _ = conspect.render(obj, data())          # вторая сборка: версия уже учтена
        self.assertIn("Стенограмма: версия 3\n", md2)

    def test_quotes_line_not_duplicated(self):
        obj = model_obj(template="Видно ⟦q1⟧.", quotes={}, unlinked=[], unlinked_count=1)
        md, _ = conspect.render(obj, data())
        self.assertEqual(md.count("Цитат:"), 1)


WORDS = "мы решили купить новый стол сегодня".split()


def spoken(speaker, revision=3):
    return {"recording_id": "r1", "source_revision": revision,
            "segments": [{"speaker": speaker, "words": [{"word_id": f"w{i}", "w": w, "s": float(i), "e": i + .9}
                                                        for i, w in enumerate(WORDS)]}],
            "review": [{"id": "a", "status": "resolved"}]}


class ReviewFindingsTests(unittest.TestCase):
    def linked(self, labels):
        obj, _ = conspect.link("Анна: «мы решили купить новый стол»", spoken("Анна"), labels=labels)
        obj.update(recording_id="r1", analysis_revision=3, assembly_revision=3)
        return obj

    def test_t260_3_speaker_change_counted_with_labels(self):
        for labels in (False, True):
            md, _ = conspect.render(self.linked(labels), spoken("Борис", 4))
            self.assertIn("изменено цитат 0, у говорящих 1", md, labels)

    def test_t260_3_unknown_speaker_is_not_zero(self):
        obj = self.linked(False)
        for quote in obj["quotes"].values():
            quote["base_speaker"] = quote["last_speaker"] = None
        md, _ = conspect.render(obj, spoken("Борис", 4))
        self.assertIn("у говорящих не определено", md)

    def test_t260_4_foreign_recording_shows_nothing_from_its_data(self):
        obj = agent_obj(recording_id="OTHER")
        md, _ = conspect.render(obj, data(title="Чужая запись", recorded_at="2026-11-20"))
        self.assertIn("Источник не подтверждён", md)
        self.assertNotIn("Чужая запись", md)
        self.assertNotIn("2026-11-20", md)
        self.assertNotIn("разобрано", md)

    def test_t260_4_conspect_without_recording_id_is_marked(self):
        obj = agent_obj()
        del obj["recording_id"]
        md, _ = conspect.render(obj, data(title="Планёрка"))
        self.assertIn("Событие: Планёрка", md)
        self.assertIn("Источник не подтверждён: у конспекта нет признака записи", md)

    def test_t260_1_missing_review_is_unknown_not_zero(self):
        without = data()
        del without["review"]
        md, _ = conspect.render(agent_obj(), without)
        self.assertIn("Места разбора: неизвестно", md)
        self.assertNotIn("мест разбора нет", md)

    def test_t260_5_own_header_is_not_duplicated(self):
        for obj in (agent_obj(), model_obj()):
            md, _ = conspect.render(obj, data(title="А"))
            again = dict(obj, template=md)
            md2, _ = conspect.render(again, data(title="А"))
            self.assertEqual(md2.count("Событие:"), 1, md2)
            relinked, _ = conspect.link(md, data(title="А"))
            self.assertNotIn("Событие:", relinked["template"])
            self.assertEqual(conspect.render(dict(relinked, recording_id="r1"), data(title="А"))[0].count("Составлен:"), 1)


    def test_t260_7_human_text_that_looks_like_the_header_survives(self):
        mine = "Событие: Мой план\nДата встречи: вторник\nСоставлен: мной\n\nОсновной текст."
        data_ = data(title="Планёрка")
        obj, _ = conspect.link(mine, data_)
        self.assertEqual(obj["template"], mine)
        md, _ = conspect.render(dict(agent_obj(), template=mine), data_)
        self.assertTrue(md.endswith("\n\n" + mine), md)
        self.assertEqual(md.count("Составлен: мной"), 1)
        # цикл render → link → render по-прежнему даёт одну шапку и сохраняет текст человека
        relinked, _ = conspect.link(md, data_)
        self.assertEqual(relinked["template"], mine)
        again, _ = conspect.render(dict(agent_obj(), template=relinked["template"]), data_)
        self.assertEqual(again.count("Составлен: ИИ-агентом"), 1)
        self.assertTrue(again.endswith("\n\n" + mine))

    def test_t260_3_missing_quote_with_changed_speaker_is_unknown(self):
        obj = conspect.link("Анна: «мы решили купить новый стол»", spoken("Анна"))[0]
        obj.update(recording_id="r1", analysis_revision=3, assembly_revision=3)
        changed = spoken("Борис", 4)
        for seg in changed["segments"]:
            for word in seg["words"]:
                word["word_id"] = "новый-" + word["word_id"]        # слова цитаты заменены: место не найдено
                word["w"] = "иное"
        md, rep = conspect.render(obj, changed)
        self.assertTrue(rep["missing"])
        self.assertIn("у говорящих не определено", md)
        self.assertNotIn("у говорящих 0", md)

    def test_t260_10_human_line_after_the_header_survives(self):
        mine = "Моя строка сразу под шапкой.\n\nОсновной текст."
        md, _ = conspect.render(agent_obj(template=mine), data(title="А"))
        head, _, rest = md.partition("\n\n")
        self.assertEqual(rest, mine)
        # человек дописал строку к шапке без пустой строки
        edited = head + "\nДопиской человека\n\nДальше."
        template = conspect.link(edited, data(title="А"))[0]["template"]
        self.assertEqual(template, "Допиской человека\n\nДальше.")
        self.assertEqual(conspect._strip_info(md), mine)

    def test_t260_10_mark_at_the_start_of_human_text_removes_nothing(self):
        mine = conspect.INFO_MARK + "\nПервый абзац человека.\n\nВторой абзац."
        self.assertEqual(conspect._strip_info(mine), mine)
        template = conspect.link(mine, data(title="А"))[0]["template"]
        self.assertEqual(template, mine)

    def test_t260_12_prefix_with_foreign_value_is_kept(self):
        mark = conspect.INFO_MARK + "\n"
        for line in ("Событие: Мой план", "Дата записи: вчера вечером", "Дата файла аудио: около полудня",
                     "Составлен: мной", "Стенограмма: версия моя", "Места разбора: все хорошо",
                     "Источник не подтверждён: пока не проверял"):
            text = mark + line + "\n\nДальше."
            with self.subTest(line=line, kind="после отметки"):
                self.assertEqual(conspect._strip_info(text), text)
                self.assertEqual(conspect.link(text, data(title="А"))[0]["template"], text)
            real, _ = conspect.render(agent_obj(template="Текст."), data(title="А", recorded_at="2026-11-20"))
            head = real.rsplit("\n\nТекст.", 1)[0]
            with self.subTest(line=line, kind="после шапки без пустой строки"):
                kept = conspect._strip_info(head + "\n" + line + "\n\nТекст.")
                self.assertEqual(kept, line + "\n\nТекст.")

    def test_t260_12_real_headers_are_stripped_without_duplicates(self):
        foreign = agent_obj(recording_id="OTHER")
        legacy = agent_obj()
        del legacy["recording_id"]
        for name, obj in (("агент", agent_obj()), ("модель", model_obj()), ("чужой источник", foreign),
                          ("без записи", legacy)):
            with self.subTest(name):
                md, _ = conspect.render(obj, data(title="А", recorded_at="2026-11-20"))
                self.assertEqual(md.count(conspect.INFO_MARK), 1)
                relinked = conspect.link(md, data(title="А"))[0]["template"]
                self.assertNotIn(conspect.INFO_MARK, relinked)
                self.assertNotIn("Составлен:", relinked)
                again, _ = conspect.render(dict(obj, template=md), data(title="А", recorded_at="2026-11-20"))
                self.assertEqual(again.count(conspect.INFO_MARK), 1)
                self.assertEqual(again.count("Составлен:"), 1)

    def test_recorded_at_that_is_not_a_date_falls_back_to_the_file(self):
        md, _ = conspect.render(agent_obj(), data(recorded_at="вчера вечером"))
        self.assertIn("Дата записи: не установлена", md)


def v1_obj(**extra):
    """Свёртка версии 1: от модели, без меток и политики цитат; в шаблоне нет строки «Создан моделью»."""
    return {"template": "Текст модели.", "quotes": {}, "recording_id": "r1", "analysis_revision": None,
            "provenance": "model", **extra}


LEAD = "# Конспект\n\nСоздан моделью; проверка человеком не подтверждена.\n\n"


class RecheckO260Tests(unittest.TestCase):
    """Перепроверка PR №260 (О260-1, О260-2): оговорка свёртки версии 1 и авторство конспекта агента."""

    def test_o260_1_v1_header_survives_every_rebuild(self):
        obj = v1_obj()
        first, _ = conspect.render(obj, data(title="Планёрка"))
        self.assertTrue(first.startswith(LEAD + conspect.INFO_MARK + "\nСобытие: Планёрка\n"), first)
        self.assertEqual(first.count("Создан моделью"), 1)
        self.assertIn("Составлен: моделью OpenAI через OpenCode\n", first)
        self.assertTrue(first.endswith("\n\nТекст модели."))
        for _ in range(2):                       # пересборка (_rerender_locked вызывает только render): тот же файл
            again, _ = conspect.render(obj, data(title="Планёрка"))
            self.assertEqual(again, first)

    def test_o260_1_no_caveat_after_human_confirmed_current_revision(self):
        md, _ = conspect.render(v1_obj(analysis_revision=3), data())
        self.assertTrue(md.startswith("# Конспект\n\nСоздан моделью.\n\n" + conspect.INFO_MARK), md)
        self.assertNotIn("проверка человеком не подтверждена", md)

    def test_o260_1_text_that_already_has_the_lead_is_not_doubled(self):
        first, _ = conspect.render(v1_obj(), data())
        for template in (first, LEAD + "Текст модели."):
            md, _ = conspect.render(v1_obj(template=template), data())
            self.assertEqual(md.count("Создан моделью"), 1, md)
            self.assertEqual(md.count(conspect.INFO_MARK), 1, md)
            self.assertTrue(md.startswith(LEAD + conspect.INFO_MARK), md)

    def test_o260_1_screen_shows_the_caveat_for_v1(self):
        import core_screen
        header, sections = core_screen._conspect_screen_text(v1_obj(), lambda: data(title="Планёрка"))
        self.assertIn("Создан моделью; проверка человеком не подтверждена.", header)
        self.assertIn("Составлен: моделью OpenAI через OpenCode", header)
        self.assertEqual([item["text"] for item in sections], ["Текст модели."])

    def test_o260_2_agent_text_that_starts_like_the_lead_is_not_signed_by_the_model(self):
        mine = "# Конспект\n\nСоздан моделью Claude по стенограмме.\n\nИтог встречи."
        md, _ = conspect.render(agent_obj(template=mine), data(title="Планёрка"))
        self.assertIn("Составлен: ИИ-агентом\n", md)
        self.assertNotIn("OpenAI", md)
        self.assertNotIn("OpenCode", md)
        self.assertIn("Создан моделью Claude по стенограмме.", md)         # слова агента не тронуты
        self.assertEqual(md.count("Создан моделью"), 1)
        # цикл приёма: link → render не меняет авторство
        relinked, _ = conspect.link(md, data(title="Планёрка"))
        again, _ = conspect.render(dict(relinked, recording_id="r1"), data(title="Планёрка"))
        self.assertIn("Составлен: ИИ-агентом\n", again)
        self.assertNotIn("OpenAI", again)

    def test_t271_1_reply_that_starts_with_the_program_lead_keeps_the_caveat(self):
        import core_screen
        # ответ модели версии 1 начинается ровно со строки без оговорки (T271-1)
        obj = v1_obj(template="# Конспект\n\nСоздан моделью.\n\nТекст модели.")
        first, _ = conspect.render(obj, data(title="Планёрка"))               # первый файл
        self.assertTrue(first.startswith(LEAD + conspect.INFO_MARK + "\n"), first)
        self.assertEqual(first.count("Создан моделью"), 1)
        again, _ = conspect.render(obj, data(title="Планёрка"))               # пересборка
        self.assertEqual(again, first)
        header, sections = core_screen._conspect_screen_text(obj, lambda: data(title="Планёрка"))     # экран
        self.assertIn("Создан моделью; проверка человеком не подтверждена.", header)
        self.assertEqual([item["text"] for item in sections], ["Текст модели."])
        # человек подтвердил ревизию стенограммы: оговорки нет; стенограмма изменилась — оговорка вернулась
        confirmed, _ = conspect.render(dict(obj, analysis_revision=3), data())
        self.assertTrue(confirmed.startswith("# Конспект\n\nСоздан моделью.\n\n" + conspect.INFO_MARK), confirmed)
        self.assertNotIn("проверка человеком не подтверждена", confirmed)
        changed, _ = conspect.render(dict(obj, analysis_revision=3), dict(data(), source_revision=4))
        self.assertTrue(changed.startswith(LEAD + conspect.INFO_MARK), changed)

    def test_o271_1_lead_inside_the_template_follows_the_confirmation(self):
        # агент повторно передал готовый файл модели: строка из шаблона не застывает
        first, _ = conspect.render(v1_obj(), data(title="Планёрка"))
        for text in (first, LEAD + "Текст модели."):
            relinked, _ = conspect.link(text, data(title="Планёрка"))
            obj = dict(relinked, recording_id="r1")
            pending, _ = conspect.render(dict(obj, analysis_revision=2), data(title="Планёрка"))
            self.assertTrue(pending.startswith(LEAD + conspect.INFO_MARK), pending)
            done, _ = conspect.render(dict(obj, analysis_revision=3), data(title="Планёрка"))
            self.assertTrue(done.startswith("# Конспект\n\nСоздан моделью.\n\n" + conspect.INFO_MARK), done)
            self.assertNotIn("проверка человеком не подтверждена", done)
            self.assertEqual(done.count("Создан моделью"), 1)
            self.assertIn("Составлен: ИИ-агентом\n", done)

    def test_o271_2_model_reply_with_its_own_created_by_line_still_gets_the_caveat(self):
        import core_screen
        for theirs in ("Создан моделью по стенограмме.", "Создан моделью, проверено Claude."):
            with self.subTest(theirs):
                text = f"# Конспект\n\n{theirs}\n\nТекст модели."
                obj = v1_obj(template=text)
                first, _ = conspect.render(obj, data(title="Планёрка"))             # первый файл
                self.assertTrue(first.startswith(LEAD + conspect.INFO_MARK + "\n"), first)
                self.assertTrue(first.endswith("\n\n" + text), first)               # слова модели на месте
                self.assertIn("Составлен: моделью OpenAI через OpenCode\n", first)
                self.assertEqual(conspect.render(obj, data(title="Планёрка"))[0], first)       # пересборка
                header, sections = core_screen._conspect_screen_text(obj, lambda: data(title="Планёрка"))
                self.assertIn("Создан моделью; проверка человеком не подтверждена.", header)         # экран
                self.assertIn(theirs, "\n\n".join(item["text"] for item in sections))
                done, _ = conspect.render(dict(obj, analysis_revision=3), data(title="Планёрка"))
                self.assertTrue(done.startswith("# Конспект\n\nСоздан моделью.\n\n" + conspect.INFO_MARK), done)
                self.assertNotIn("проверка человеком не подтверждена", done)          # оговорка программы снята
                self.assertTrue(done.endswith("\n\n" + text), done)                  # строка модели осталась
                changed, _ = conspect.render(dict(obj, analysis_revision=3), dict(data(), source_revision=4))
                self.assertTrue(changed.startswith(LEAD + conspect.INFO_MARK), changed)

    def test_o271_1_foreign_words_after_created_by_model_are_never_rewritten(self):
        mine = "# Конспект\n\nСоздан моделью Claude по стенограмме.\n\nИтог встречи."
        for revision in (2, 3):
            md, _ = conspect.render(agent_obj(template=mine, analysis_revision=revision), data(title="Планёрка"))
            self.assertTrue(md.startswith("# Конспект\n\nСоздан моделью Claude по стенограмме.\n\n" + conspect.INFO_MARK), md)

    def test_o260_2_real_model_conspect_is_still_signed_by_the_model(self):
        for obj in (v1_obj(), model_obj(), model_obj(provenance="model"), v1_obj(quote_policy=1)):
            md, _ = conspect.render(obj, data(title="Планёрка"))
            self.assertIn("Составлен: моделью OpenAI через OpenCode\n", md, obj)


if __name__ == "__main__":
    unittest.main()
