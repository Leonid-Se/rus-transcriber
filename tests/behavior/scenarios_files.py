"""Эталонные сценарии поведения: свёртка по сохранённому ответу модели (S15).

Продолжение `scenarios.py` (план правил кодом, Б.4). Регистрация — в конце `scenarios.py`. Все данные
синтетические: `tests/ch0_samples.py`, облако подменено. Рабочий код не меняется."""
import copy
from unittest import mock

from kit import Golden

def s07(ctx):
    """Старый файл остаётся на диске после отказа открыть его как запись."""
    import recordings
    import storage

    g = Golden("S07", "Прежние файлы записи: отказ открыть без базы", human=True)
    document = ctx.root / "sample.transcript.json"
    original = b'{"segments": []}'
    document.write_bytes(original)
    original_entries = set(ctx.root.iterdir())
    database = ctx.root / "state.sqlite3"
    try:
        recordings.open_for_document(document, path=database)
    except storage.StorageError as ex:
        g.line(str(ex))
    else:
        raise AssertionError("старый файл открылся без базы")
    assert document.read_bytes() == original
    assert not database.exists()
    assert set(ctx.root.iterdir()) == original_entries
    g.line("Старый файл сохранён, база не создана. Состав папки не изменился.")
    return g.text()


def _repair_world():
    """Запись с двумя репликами и сохранённым ответом модели (облако не вызывалось): помощники
    `test_quote_repair.RepairBase`; уборку (`doCleanups`) делает вызывающий."""
    import test_quote_repair as Q

    class World(Q.RepairBase):
        def runTest(self):  # noqa: N802 — нужен экземпляру TestCase
            pass
    world = World()
    world.setUp()
    return world


_HIDE_IN_MD = ("Событие:", "Дата файла аудио:")      # имя синтетического файла и сегодняшняя дата


def _conspect_view(g, world, recording):
    """Свёртка, как её видит человек: разделы с цитатами, учёт цитат, найденные и ненайденные, файл `.md`."""
    payload, md = world.conspect_files(recording)
    g.line(f"ревизия свёртки: {world.revision(recording)}; цитат без проверки: {payload['unlinked_count']}")
    current = world.store.get_current(recording)["transcript"]["payload"]
    by_id = {w["word_id"]: w["w"] for seg in current["segments"] for w in seg["words"] if w.get("word_id")}
    for n, section in enumerate(payload["evidence"], 1):
        # опора раздела — сами слова стенограммы по ID (связка «свёртка → стенограмма»), а не их число
        support = " ".join(by_id.get(i, "<нет в стенограмме>") for i in section["evidence"])
        g.line(f"раздел {n}: {section['text']}")
        g.line(f"   опора ({len(section['evidence'])} слов): {support}")
    for qid in sorted(payload["quotes"]):
        q = payload["quotes"][qid]
        g.line(f"цитата {qid} найдена: «{q['author']}» — {q.get('base_speaker')}")
    for item in payload["unlinked"]:
        text = payload["evidence"][item["section"]]["text"]
        g.line(f"цитата {item['id']} НЕ найдена: «{item['quote']}» (раздел {item['section'] + 1}, причина: "
               f"{item['why']}; место в тексте: {text[item['at'][0]:item['at'][1]]})")
    g.line("файл .md:")
    for line in md.splitlines():
        if not line.startswith(_HIDE_IN_MD):
            g.line(f"   {line}" if line else "")


def _repair_case(g, title, answer, show_before=False, **ready_kwargs):
    import test_quote_repair as Q
    g.section(title)
    world = _repair_world()
    try:
        request, recording = world.ready(**ready_kwargs)
        import workflow
        if show_before:
            g.line("до исправления:")
            _conspect_view(g, world, recording)
        files_before = world.conspect_files(recording)
        model_before = copy.deepcopy(workflow.get(world.store, request)["model_result"])
        revision = world.revision(recording)
        if answer is None:
            return
        res = world.run_repair(request, answer)
        g.line(f"ответ программы: исправлено {res['fixed']}, кавычки сняты {res['unquoted']}, не найдено "
               f"{res['failed']}, осталось для следующего раза {res['left']}; "
               f"новая ревизия свёртки: {'да' if res['conspect_revision'] > revision else 'нет'}")
        g.line(f"в облако ушёл вызовов: {len(world.client.calls)}")
        if world.conspect_files(recording) == files_before:
            g.line("свёртка и её файл не изменились: да")
        else:
            g.line("после исправления:")
            _conspect_view(g, world, recording)
        g.line("исходный ответ модели цел: "
               + ("да" if workflow.get(world.store, request)["model_result"] == model_before else "нет"))
    finally:
        world.doCleanups()


def s15(ctx):
    """Свёртка по сохранённому ответу модели (РАР-7): цитаты найдены и не найдены, исправление по просьбе
    человека (подделка облака, как в `test_quote_repair`), отказы, проверка разделов и отсылок на ответах
    пробы Ч-0 (`ch0_samples`). Облака и сети нет."""
    import json
    import test_ch0a_sections_rules as ch0
    import test_quote_repair as Q
    import llm_provider
    import workflow
    import model_tasks
    import ch0_samples as samples
    g = Golden("S15", "Свёртка по сохранённому ответу модели: цитаты, исправление по просьбе, проверка разделов", human=False)
    g.roots.append(ctx.root)
    _repair_case(g, "1. Ответ модели принят: три цитаты из пяти не нашлись в стенограмме", None,
                 show_before=True)
    g.section("2. Отказ без согласия и порог доступности")
    world = _repair_world()
    try:
        request, recording = world.ready()
        problem = workflow.quote_repair_problem(world.store, workflow.get(world.store, request))
        g.line(f"3 ненайденных из 5: {problem or 'исправление доступно'}")
        # клиент облака — заглушка, которая роняет сценарий при создании: сломанная защита даёт красный тест, не сеть
        cloud = mock.Mock(side_effect=AssertionError("облако вызвано без согласия человека"))
        with mock.patch.object(llm_provider, "OpenCodeTextClient", cloud):
            try:
                workflow.repair_quotes(world.store, request, via="mcp", allow_cloud_model=False)
                g.line("без согласия: вызов не отказал")
            except AssertionError:
                raise
            except Exception as ex:                                              # CoreError/ValueError: текст важен
                g.line(f"без согласия человека: отказ — {ex}")
        assert not cloud.called, "облако вызвано без согласия человека"
        g.line("клиент облака создан: нет")
        g.line(f"запусков исправления записано: {len(world.runs(request))}")
    finally:
        world.doCleanups()
    world = _repair_world()
    try:
        request, recording = world.ready(texts=["Итог: «решили перенести».", "Потом «согласен с этим», «нет такого»."])
        problem = workflow.quote_repair_problem(world.store, workflow.get(world.store, request))
        g.line(f"1 ненайденная из 4 (ниже порога): {problem or 'доступно'}")
    finally:
        world.doCleanups()
    _repair_case(g, "3. Исправление по просьбе: одна цитата исправлена, у одной сняты кавычки, одна осталась",
                 Q.reply(q1="перенести срок", q2=None, q3="нет такого"))
    _repair_case(g, "4. Исправление: модель вернула негодное — ничего не меняется",
                 Q.reply(q1="…", q2="слов нет в записи", q3="нет такого"))
    g.section("5. Проверка ответа модели по разделам (образцы пробы Ч-0, `model_tasks.validate`)")
    short = ch0.sized_task(samples.SHORT_POINT_WORDS)
    long_part = model_tasks.part_task(ch0.sized_task(samples.LONG_POINT_WORDS, samples.LONG_PARTS), 1)
    for name, task, raw in (("короткий, ответ", short, samples.SHORT_RESPONSE_1),
                            ("короткий, исправление", short, samples.SHORT_RESPONSE_2),
                            ("длинный, часть 1, ответ", long_part, samples.LONG_RESPONSE_1),
                            ("длинный, часть 1, исправление", long_part, samples.LONG_RESPONSE_2)):
        response = json.loads(raw)
        try:
            result = model_tasks.validate(task, response, current_revision=1)
        except ValueError as ex:
            g.line(f"{name}: ответ ОТВЕРГНУТ — {ex}")
            continue
        notes = result.get("also_adjusted", [])
        kinds = {}
        for note in notes:
            kinds[note["reason"]] = kinds.get(note["reason"], 0) + 1
        g.line(f"{name}: ответ принят, разделов {len(result['sections'])}, ссылок «см. также» "
               f"{sum(len(s['also']) for s in result['sections'])}, исправлено программой {kinds or 'ничего'}")
    return g.text()
