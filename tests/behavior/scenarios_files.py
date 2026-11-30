"""Эталонные сценарии поведения: старые файлы записи (S07) и свёртка по сохранённому ответу модели (S15).

Продолжение `scenarios.py` (план правил кодом, Б.4). Регистрация — в конце `scenarios.py`. Все данные
синтетические: образцы `tests/legacy_samples` и `tests/ch0_samples.py`, облако подменено. Рабочий код не меняется."""
import copy
import json
from pathlib import Path
from unittest import mock

import kit
from kit import Golden

import legacy_read  # noqa: E402

# случаи S07: (имя из `test_legacy_read.CASES` или образец, что показывает)
S07_CASES = [
    ("built", "образец: ответ r3 применён, r4 ждёт «Применить»"),
    ("built_archive", "после пересборки пакета: в папке разбора есть архив редакции"),
    ("waiting", "вторая запись: ответ ждёт «Применить» на той же ревизии"),
    ("built_human_edit", "слово места r4 исправлено в файле правкой автора human (чтение автора правки не показывает)"),
    ("built_agent_edit", "то же, но автор правки claude (чтение выдаёт то же, что для human)"),
    ("built_overlap", "две ждущие карточки на одних словах"),
    ("built_old_card", "ждущая карточка старого вида без ID слов, перекрывает r4"),
    ("built_word_missing", "слова места r4 в стенограмме нет"),
    ("built_no_actor", "ответ без автора — «Применить» откажет целиком"),
    ("built_skip", "пропуск — не ждёт «Применить»"),
    ("built_revert", "отмена внесённого ответа"),
    ("waiting_free", "свой ответ человека"),
    ("waiting_negative", "свой ответ-отрицание"),
    ("built_pause", "место-пауза с «Оставить как есть»"),
]


def _legacy_view(g, rep):
    """Чтение, как его видит человек и агент: стенограмма, пакет разбора, подсказки; без путей, хэшей, версий."""
    tr = rep["transcript"]
    g.line(f"стенограмма: реплик {tr['segments']}, слов {tr['words']}, говорящие: {', '.join(tr['speakers']) or '—'}; "
           f"мест {tr['places']}, открытых {tr['places_open']}")
    for line in tr["lines"]:
        g.line(f"   {line}")
    g.line(f"файл .md рядом: {'есть' if rep.get('md') else 'нет'}")
    pk = rep.get("review_pack")
    if not pk:
        g.line("папки разбора нет")
    else:
        g.line(f"папка разбора: карточек {pk['cards']}, исходная ревизия стенограммы {pk['source_revision']}; "
               f"состояния {kit.dump(pk['states'])}")
        g.line(f"подсказки «на месте ли слова»: {kit.dump(pk['apply_hints'])}")
        g.line(f"«Применить» откажет целиком: {pk.get('apply_refused') or 'нет'}")
        for row in pk["archives"]:
            g.line(f"архив редакции: ответов {row['answers']}, применено {row['applied']}, карточек {row['cards']}")
        for it in pk["items"]:
            g.line(f"{it['card']}. {it['id']} «{it.get('text')}» ({it.get('speaker')}, {it.get('t')}): "
                   f"{it['question']}; варианты: {'; '.join(it['options'])}")
            g.line(f"   состояние: {it['state']}" + (f" — {it['why']}" if it.get("why") else ""))
            if it.get("answer"):
                a = it["answer"]
                g.line("   ответ: " + kit.dump({k: a[k] for k in ("kind", "option", "text", "actor_kind", "source")
                                                if a.get(k) is not None}))
            if it.get("preview"):
                g.line(f"   было → станет: «{it['preview'].get('before')}» → «{it['preview'].get('after')}»")
            if it.get("apply_hint"):
                g.line(f"   подсказка: {it['apply_hint']}")
    for row in rep.get("conspects") or []:
        g.line("свёртка в файлах: " + kit.dump({k: v for k, v in row.items() if k not in ("file", "sha256")}))
    g.line(f"чтение что-то записало: {'да' if rep.get('writes') else 'нет'}")


def s07(ctx):
    """Старые файлы записи рядом с аудио (прежний файловый режим): только чтение `legacy_read.read` —
    то, что отвечают `rt.py legacy-read` и MCP `read_legacy_files`. По образцам `tests/legacy_samples` и
    правкам `test_legacy_read.CASES`; чтение не меняет ни одного файла."""
    import legacy_sample_loader as samples
    import test_legacy_read as legacy_tests
    g = Golden("S07", "Прежние файлы записи: только чтение (legacy-read)", human=True)
    g.roots.append(ctx.root)
    for n, (case, what) in enumerate(S07_CASES, 1):
        g.section(f"{n}. {case} — {what}")
        side, jp = legacy_tests.make_case(case, ctx.root / case)
        before = legacy_tests.snapshot(side.parent)
        rep = legacy_read.read(str(jp))
        _legacy_view(g, rep)
        g.line(f"файлы записи после чтения не изменились: {'да' if legacy_tests.snapshot(side.parent) == before else 'нет'}")
    g.section(f"{len(S07_CASES) + 1}. saved — один файл стенограммы без папки разбора")
    side = ctx.root / "saved" / "запись.rus-transcriber"
    audio = ctx.root / "saved" / "запись.wav"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"synthetic audio")
    jp = samples.load("saved", side, audio)
    before = legacy_tests.snapshot(side.parent)
    _legacy_view(g, legacy_read.read(str(jp)))
    g.line(f"файлы записи после чтения не изменились: {'да' if legacy_tests.snapshot(side.parent) == before else 'нет'}")
    g.section(f"{len(S07_CASES) + 2}. Отказы чтения")
    for what, path in (("файла нет", ctx.root / "нет.transcript.json"), ("не стенограмма (звук)", audio)):
        try:
            legacy_read.read(str(path))
            g.line(f"{what}: чтение не отказало")
        except legacy_read.LegacyReadError as ex:
            g.line(f"{what}: отказ — {ex}")
    return g.text()


# ---------- S15: свёртка по сохранённому ответу модели ----------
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
