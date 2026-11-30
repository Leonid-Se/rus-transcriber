"""Эталонные сценарии поведения с голосами: S02, S08, S10, S14 (план правил кодом, Б.4).

Каждый сценарий выполняется в отдельном процессе песочницы (`sandboxed.call`, помощник `voicekit` из №296): настоящий
`worker.main` с подменёнными разметкой, звуком, моделями распознавания и `FakeEmbedder`; профили и записи — синтетика.
Этот модуль в процессе тестов программу не импортирует: всё, что её загружает, — внутри функций `*_inside`,
которые вызываются только в процессе песочницы. Метка Ч — сценарий про имена, подтверждения и профили (Б.6).
Рабочий код не меняется; находки — в описании PR."""
import json

import kit
import sandboxed
from kit import Golden


def s02(ctx):
    return sandboxed.call(__file__, "s02_inside")


def s08(ctx):
    return sandboxed.call(__file__, "s08_inside")


def s10(ctx):
    return sandboxed.call(__file__, "s10_inside")


def s14(ctx):
    return sandboxed.call(__file__, "s14_inside")


# ---------- общее (внутри процесса песочницы) ----------
def _lines(g, run):
    """Реплики стенограммы: время, кто говорит [метка], начало текста и число слов (текст целиком не нужен)."""
    import voicekit as V
    for seg in V.load(run.jp).get("segments", []):
        words = (seg.get("text") or "").split()
        g.line(f"   {seg['start']:.1f}–{seg['end']:.1f} {seg['speaker']} [{seg.get('label')}]: "
               f"{' '.join(words[:3])}… ({len(words)} сл.)")


def _match(g, run):
    match = run.quality.get("match") or {}
    g.line("сопоставление с профилем: "
           + (", ".join(f"{k} → {v['name']}" for k, v in sorted(match.items())) or "нет"))


def _names_state(g, run):
    import voicekit as V
    d = V.load(run.jp)
    g.line(f"имена: {kit.dump(d.get('speaker_names'))}; на репликах: {', '.join(d.get('speakers') or [])}")
    g.line(f"источник имён: {d.get('names_source')}; names_confirmed: {d.get('names_confirmed')}")


def _learning(g, w, run, before):
    q = run.quality
    g.line(f"пополнение профиля: {kit.dump(q.get('voice_auto_learn'))}")
    g.line(f"учтены записи: {kit.dump(q.get('learned_from'))}")
    g.line(f"отбор: {kit.dump(q.get('voice_selection_report'))}")
    g.line(f"voices.json изменён: {w.changed(before)}")
    for line in w.profile_lines():
        g.line(f"   {line}")


def _with_confirmed_source(ctx, group, V):
    """Мир группы `group` с прежней записью `one`, где имена подтверждены человеком (источник пополнения)."""
    T = V.Turn
    w = V.World(ctx, group)
    w.vocab({"Анна": "f", "Борис": "m"})
    one = w.recording("one", [T(0.5, 12.0, "Анна", "SPEAKER_00"), T(12.5, 24.0, "Борис", "SPEAKER_01")])
    first = w.run(one, "--names", "Анна,Борис", "--group", group)
    V.confirm_names(first, {"Спикер 1": "Анна", "Спикер 2": "Борис"})
    return w


def _guest_places(g, run, rec):
    """Слова незнакомого «Гостя» и что с ними сделала программа (T298-1, T298-4): каждое слово гостя — кому
    приписано и покрыто ли оно открытым местом `voice` (место, где человек может решить, кто говорил). Слова под
    своей меткой — отдельной строкой. Не покрытое слово, приписанное известному имени, — НАХОДКА Э-S02-1: поведение
    программы, в эталоне названо, а не спрятано."""
    import voicekit as V
    data = V.load(run.jp)
    places = [it for it in data.get("review") or [] if "voice" in (it.get("reasons") or [])
              and it.get("status", "open") == "open"]
    start, end = min(t.s for t in rec.turns if t.voice == "Гость"), max(t.e for t in rec.turns if t.voice == "Гость")
    spoken = [(float(w["s"]), seg["speaker"], seg.get("label"), w.get("w")) for seg in data.get("segments", [])
              for w in seg.get("words") or [] if start - 0.01 <= float(w["s"]) < end]
    own = [x for x in spoken if x[2] == "Спикер 3"]
    known = [x for x in spoken if x[2] != "Спикер 3"]

    def covered(t):
        return any(float(it.get("t1", it.get("t", 0))) - 0.05 <= t <= float(it.get("t2", it.get("t", 0))) + 0.05
                   for it in places)

    g.line(f"слов гостя в записи: {len(spoken)}; под своей меткой «Спикер 3»: {len(own)}; "
           f"отдано известным именам: {len(known)} ({', '.join(sorted({x[1] for x in known})) or '—'})")
    if not known:
        return
    bare = [x for x in known if not covered(x[0])]
    g.line(f"из отданных известным именам слов покрыто открытым местом voice: {len(known) - len(bare)}; "
           f"не покрыто: {len(bare)}")
    g.line("это ТЕКУЩЕЕ ПРИПИСЫВАНИЕ программы: автор слов гостя не подтверждён, места voice открыты для человека")
    if bare:
        g.line("НАХОДКА Э-S02-1: слова гостя, отданные известному имени без открытого места для человека: "
               + "; ".join(f"{t:.1f} с «{w}» → {name}" for t, name, _label, w in bare))
    if not places:
        raise AssertionError("слова гостя отданы известному имени, а открытых мест voice нет совсем")


def _next_recording(w, name):
    import voicekit as V
    T = V.Turn
    return w.recording(name, [T(0.5, 8.0, "Борис", "SPEAKER_00"), T(8.5, 16.0, "Анна", "SPEAKER_01")])


# ---------- S02 ----------
def s02_inside():
    import voicekit as V
    T = V.Turn
    g = Golden("S02", "Профили есть, имена названы; опора голоса: мало, достаточно (граница 10 с)", human=True)
    g.roots.append(sandboxed.root())
    ctx = kit.Ctx("s02")
    try:
        w = V.World(ctx, "g")
        w.vocab({"Анна": "f", "Борис": "m"})
        w.profile({"Анна": [("Анна", 40, "old1")], "Борис": [("Борис", 40, "old1")]})
        for seconds in (5.0, 9.5, 10.5, 12.0):
            g.section(f"С профилем: незнакомый голос «Гость» говорит {seconds} с")
            rec = w.recording(f"guest{int(seconds * 10)}", [
                T(0.5, 8.0, "Анна", "SPEAKER_00"), T(8.5, 16.0, "Борис", "SPEAKER_01"),
                T(16.5, 16.5 + seconds, "Гость", "SPEAKER_02")])
            before = w.snapshot()
            run = w.run(rec, "--names", "Анна,Борис", "--group", w.group)
            _lines(g, run)
            _match(g, run)
            g.line("границы числа голосов, переданные разметке: " + kit.dump(run.diarize))
            g.line(f"voices.json изменён: {w.changed(before)}")
            _guest_places(g, run, rec)
            kit.places(g, run.jp)
        w2 = V.World(ctx, "g2")
        w2.vocab({"Анна": "f", "Борис": "m"})
        g.section("Для сравнения: профиля нет, тот же гость 5 с")
        rec = w2.recording("noprofile", [T(0.5, 8.0, "Анна", "SPEAKER_00"), T(8.5, 16.0, "Борис", "SPEAKER_01"),
                                         T(16.5, 21.5, "Гость", "SPEAKER_02")])
        run = w2.run(rec, "--names", "Анна,Борис", "--group", w2.group)
        _lines(g, run)
        _match(g, run)
        kit.places(g, run.jp)
        return g.text()
    finally:
        ctx.close()


# ---------- S08 ----------
def s08_inside():
    import asyncio
    from unittest import mock
    import confirm
    import server
    import voicekit as V
    T = V.Turn
    g = Golden("S08", "Переименование метки и подтверждение имён (сейчас — флаг на всю запись)", human=True)
    g.roots.append(sandboxed.root())
    ctx = kit.Ctx("s08")
    try:
        w = V.World(ctx, "g")
        w.vocab({"Анна": "f", "Борис": "m", "Вера": "f"})
        w.profile({"Анна": [("Анна", 40, "old1")], "Борис": [("Борис", 40, "old1")]})
        rec = w.recording("meet", [T(0.5, 8.0, "Анна", "SPEAKER_00"), T(8.5, 16.0, "Борис", "SPEAKER_01"),
                                   T(16.5, 29.0, "Гость", "SPEAKER_02")])
        run = w.run(rec, "--names", "Анна,Борис,Вера", "--group", w.group)
        shown = []

        def rename(names, human, target):
            """`rename_speakers` (инструмент MCP) с окном подтверждения: `human` — что нажмёт человек (тестовый
            исполнитель песочницы); -> (ответ программы без путей, текст окна)."""
            def ask(text, timeout):
                shown.append(text)
                return human
            shown.clear()
            with mock.patch.object(confirm, "dialog_available", return_value=True), \
                    mock.patch.object(confirm, "ask_dialog", ask):
                out = asyncio.run(server.rename_speakers(target.job, names))
            try:
                out = json.loads(out)
                out.pop("markdown", None)
            except ValueError:
                pass
            return out, (shown[0] if shown else "(окно не показано)")

        g.section("1. Сразу после обработки: имена по профилю, человек их не подтверждал")
        _lines(g, run)
        _names_state(g, run)

        ghost = w.run(w.recording("ghost", [T(0.5, 8.0, "Анна", "SPEAKER_00"), T(8.5, 16.0, "Борис", "SPEAKER_01")]),
                      "--names", "Анна,Борис", "--group", w.group)
        steps = [("2. Человек в окне нажал «Нет»", {"Спикер 3": "Вера"}, False, run),
                 ("3. Подтверждена одна метка: «Спикер 3» → Вера (имена Анны и Бориса человек не трогал)",
                  {"Спикер 3": "Вера"}, True, run),
                 ("4. Исправлено уже данное имя: «Борис» → «Борис П.»", {"Борис": "Борис П."}, True, run),
                 ("5. Другая, ещё не подтверждённая запись: подпись метки, которой в ней нет («Спикер 9» → Вера)",
                  {"Спикер 9": "Вера"}, True, ghost)]
        g.section("1б. Вторая запись, имена по профилю, человек их не подтверждал")
        _lines(g, ghost)
        _names_state(g, ghost)
        for title, names, human, target in steps:
            run_ = target
            g.section(title)
            out, window = rename(names, human, run_)
            g.line("окно показало:")
            for line in window.splitlines():
                g.line(f"   {line}")
            g.line("ответ программы: " + (kit.dump(out) if not isinstance(out, str) else out))
            _names_state(g, run_)
        g.section("6. Записано в confirmations.log (без времени)")
        for line in confirm.LOG.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            row.pop("at", None)
            g.line(kit.dump(row))
        return g.text()
    finally:
        ctx.close()


# ---------- S10 ----------
def s10_inside():
    import voicekit as V
    T = V.Turn
    g = Golden("S10", "Обучение профиля: подтверждённые записи идут в профиль, неподтверждённые (в том числе с именами по профилю) — нет", human=True)
    g.roots.append(sandboxed.root())
    ctx = kit.Ctx("s10")
    try:
        w = V.World(ctx, "g")
        w.vocab({"Анна": "f", "Борис": "m", "Вера": "f"})
        one = w.recording("one", [T(0.5, 12.0, "Анна", "SPEAKER_00"), T(12.5, 24.0, "Борис", "SPEAKER_01")])
        first = w.run(one, "--names", "Анна,Борис,Вера", "--group", "g")
        g.section("1. Первая запись: профиля нет, имена не подтверждены")
        _lines(g, first)
        _names_state(g, first)

        g.section("2. Вторая запись: прежняя не подтверждена — профиль не пополняется")
        before = w.snapshot()
        second = w.run(_next_recording(w, "two"), "--names", "Анна,Борис,Вера", "--group", "g")
        _learning(g, w, second, before)

        g.section("3. Человек подтвердил имена первой записи; третья запись")
        V.confirm_names(first, {"Спикер 1": "Анна", "Спикер 2": "Борис"})
        _names_state(g, first)
        before = w.snapshot()
        third = w.run(_next_recording(w, "three"), "--names", "Анна,Борис,Вера", "--group", "g")
        _learning(g, w, third, before)

        g.section("4. Запись с тремя голосами: подтверждены только два имени, у третьего голоса — метка")
        four = w.recording("four", [T(0.5, 12.0, "Анна", "SPEAKER_00"), T(12.5, 24.0, "Борис", "SPEAKER_01"),
                                    T(24.5, 36.5, "Вера", "SPEAKER_02")])
        run4 = w.run(four, "--names", "Анна,Борис,Вера", "--group", "g")
        _lines(g, run4)
        V.confirm_names(run4, {"Спикер 1": "Анна", "Спикер 2": "Борис"})
        _names_state(g, run4)
        before = w.snapshot()
        five = w.run(_next_recording(w, "five"), "--names", "Анна,Борис,Вера", "--group", "g")
        _learning(g, w, five, before)

        g.section("5. Имена присвоены профилем автоматически, человек их не подтверждал — запись в профиль не идёт")
        six = w.recording("six", [T(0.5, 14.0, "Анна", "SPEAKER_00"), T(14.5, 28.0, "Борис", "SPEAKER_01")])
        run6 = w.run(six, "--names", "Анна,Борис,Вера", "--group", "g")
        _lines(g, run6)
        _names_state(g, run6)
        before = w.snapshot()
        seven = w.run(_next_recording(w, "seven"), "--names", "Анна,Борис,Вера", "--group", "g")
        _learning(g, w, seven, before)
        g.line("запись six учтена в профиле: "
               + ("да" if "six.transcript.json" in (seven.quality.get("learned_from") or []) else "нет"))
        return g.text()
    finally:
        ctx.close()


# ---------- S14 ----------
def s14_inside():
    import core
    import product_policy
    import voicekit as V
    g = Golden("S14", "Запуск: агентский start_workflow без новых полей и экранный путь с формой «кто на записи»",
               human=True)
    g.roots.append(sandboxed.root())
    ctxs = []                                    # у каждого случая своя папка записей: имя файла в базе уникально
    cases = [
        ("1. Агент: start_workflow без новых полей", {}, False),
        ("2. Форма: «точно 2», Анна и Борис, пополнение включено",
         dict(speakers_count=2, participants="Анна, Борис", group="g1"), True),
        ("3. Форма: «примерно 3», пополнение выключено",
         dict(speakers_count=3, speakers_approx=True, participants="Анна, Борис", group="g2",
              enroll_profile=False), True),
        ("4. Форма: «возможны случайные голоса»",
         dict(stray_voices=True, group="g3", participants="Анна, Борис"), True),
    ]
    try:
        for n, (title, form, learn_first) in enumerate(cases, 1):
            g.section(title)
            ctx = kit.Ctx(f"s14-{n}")
            ctxs.append(ctx)
            group = form.get("group") or "g0"
            if learn_first:
                w = _with_confirmed_source(ctx, group, V)
            else:
                w = V.World(ctx, group)
                w.vocab({"Анна": "f", "Борис": "m"})
            rec = _next_recording(w, "next")
            policy = {"speaker_hints": product_policy.hints_from_text(
                form.get("speakers_count", 0), form.get("speakers_approx", False), form.get("participants", ""),
                form.get("group", ""), form.get("stray_voices", False), form.get("enroll_profile", True))}
            argv, _state = w.launched(core.start_workflow, str(rec.path), policy)
            g.line("аргументы worker, которые поставил запуск: " + " ".join(argv))
            before = w.snapshot()
            run = w.run(rec, *argv)
            g.line("границы числа голосов, переданные разметке: " + kit.dump(run.diarize))
            g.line(f"голоса включены: {'нет' if '--no-voices' in argv else 'да'}; "
                   f"пополнение: {kit.dump(run.quality.get('voice_auto_learn'))}")
            _match(g, run)
            g.line(f"voices.json изменён: {w.changed(before)}")
        return g.text()
    finally:
        for ctx in reversed(ctxs):
            ctx.close()
