"""Эталонные сценарии поведения: карточки и разбор (S01, S04, S05, S06, S17 плана правил кодом, Б.4).

Каждый сценарий строит запись настоящим кодом программы (`kit.record` — через `tests/db_record.py`), проходит путь
человека или агента теми же функциями, что вызывают инструменты MCP и страница карточек, и возвращает текст
эталона. Метка Ч — сценарий про ответы, подтверждения или авторство: изменение его эталона — изменение «у
человека» (Б.6). Данные синтетические."""
import copy
import http.client
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest import mock

import kit
from kit import Golden, place, segment, word

import core  # noqa: E402
import review_pack as P  # noqa: E402


# ---------- S01: два говорящих, без профилей ----------
def s01(ctx):
    """Пословная обработка (`worker.run_words`) с подменёнными моделями `test_run_words_golden` (три прохода,
    разметка, эмбеддер), без голосовых профилей и имён -> запись в базе -> стенограмма и места."""
    import numpy as np
    import test_run_words_golden as G
    import worker
    g = Golden("S01", "Два говорящих, без профилей, чистая речь", human=False)
    g.roots.append(ctx.root)
    calls = G.Calls()
    cfg = {"asr_model": "primary", "asr_backend": "onnx-cpu", "asr_device": "CPU", "asr_batch": 8,
           "asr_second_model": "second", "asr_second_batch": 1, "asr_third_model": "whisper",
           "asr_third_mode": "all", "asr_third_device": "CPU", "asr_third_backend": "", "asr_third_batch": 4,
           "asr_third_quant_cpu": "int8", "asr_third_max_repeat": 3, "emotions": False, "interaction": False,
           "review_missed": True, "word_win_near_change": 0}

    def make_asr(conf):
        model = conf.get("asr_model")
        if model == "primary":
            return G.FakeTimestamped("primary", G.PRIMARY, calls, low=G.LOW_CONFIDENCE), None
        if model == "second":
            return G.FakeTimestamped("second", G.SECOND, calls), None
        return G.FakeTexts(conf.get("asr_backend"), calls), None

    quality = {"vocab": None, "speaker_fixes": [], "vocab_fixes": [], "review": []}
    args = SimpleNamespace(whisper="", whisper_max_repeat=-1, no_emotions=True)
    audio = np.zeros(int(30 * G.SR), dtype=np.float32)
    meta = {"date_utc": "synthetic", "program": "synthetic", "packages": {}, "models": {}}
    with mock.patch.object(worker, "asr_run_metadata", return_value=meta):
        data = worker.run_words(audio, "synthetic.wav", cfg, G.Status(calls), list(G.RAW), dict(G.ORDER),
                                copy.deepcopy(G.TURNS), G.Annotation(), G.FakeEmbedder(), {}, {}, {}, [], {},
                                None, quality, make_asr, args)
    data["duration"] = "00:00:30"
    _, md, job = kit.record(ctx, data, "s01", 30)
    jp = core.job_json(job)[0]
    g.section("Говорящие")
    g.line(f"speakers: {kit.dump(data['speakers'])}; speaker_labels: {kit.dump(data['speaker_labels'])}")
    g.section("Стенограмма (файл для человека)")
    g.line(kit.transcript_md(md))
    g.section("Стенограмма для агента (read_transcript)")
    g.line(kit.transcript_agent(job))
    g.section("Места для разбора")
    kit.places(g, jp)
    listed = core.review_items(job, status="all", limit=200)
    g.line(f"review_items(status=all): всего {listed.get('total')}, по причинам {kit.dump(listed.get('by_reason'))}")
    g.section("Места для агента (review_items): варианты моделей, голоса, реплики")
    for it in listed.get("items") or []:
        g.line(kit.dump(it))
    g.line("speakers: " + kit.dump(listed.get("speakers")) + "; alt_models: " + kit.dump(listed.get("alt_models")))
    g.line("hint: " + kit.dump(listed.get("hint")))
    return g.text()


# ---------- общая запись карточек ----------
def _cards_record(ctx, name, extra=()):
    """Три реплики двух говорящих и четыре места с низкой уверенностью; extra — ещё места."""
    data = {"duration": "00:00:08", "speakers": ["Анна", "Борис"], "speaker_labels": ["Спикер 1", "Спикер 2"],
            "segments": [
                segment("Анна", "Спикер 1", [word("мы", 0.2, 0.4), word("пошли", 0.5, 0.8, 0.3),
                                             word("домой", 0.9, 1.3), word("вчера", 1.4, 1.9, 0.3)]),
                segment("Борис", "Спикер 2", [word("ну", 2.5, 2.7), word("ладна", 2.8, 3.3, 0.3),
                                              word("тогда", 3.4, 4.0)]),
                segment("Анна", "Спикер 1", [word("до", 5.0, 5.2), word("завтро", 5.3, 6.0, 0.3)])],
            "review": [place("r1", "Анна", "пошли", 0.5, 0.8), place("r2", "Анна", "вчера", 1.4, 1.9),
                       place("r3", "Борис", "ладна", 2.8, 3.3, ("asr",)),
                       place("r4", "Анна", "завтро", 5.3, 6.0)] + list(extra),
            "review_done": False, "edits": []}
    return kit.record(ctx, data, name, 8)


def _question(pid, *labels_texts):
    return {"id": pid, "question": "Как правильно?",
            "options": [{"label": label, "decision": ({"text": text} if text else {})}
                        for label, text in labels_texts]}


def _build(job, items=None, rebuild=False):
    return core.build_review_pack(job, items, rebuild)


def _refusal(fn, *args):
    try:
        return fn(*args)
    except core.CoreError as ex:
        return f"отказ: {ex}"


# ---------- S04: цикл разбора ----------
def s04(ctx):
    g = Golden("S04", "Цикл разбора: пакет → ответы → «Применить» → повторная сборка → повторное «Применить»",
               human=True)
    g.roots.append(ctx.root)
    jp, md, job = _cards_record(ctx, "s04")
    rep = _build(job, [_question("r1", ("пошли", ""), ("шли", "шли")),
                       _question("r2", ("вчера", ""), ("вечером", "вечером")),
                       _question("r3", ("ладно", "ладно"), ("как есть", ""))])
    version = rep["version"]
    g.section("Сборка пакета (build_review_pack)")
    kit.report(g, rep)
    g.section("Карточки")
    kit.cards(g, jp)
    g.section("Ответы человека на странице")
    g.line("r1 — вариант 2: " + kit.dump(kit.answer(jp, version, "r1", 1, option=1)))
    g.line("r2 — «Пропустить»: " + kit.dump(kit.answer(jp, version, "r2", 2, kind="skip")))
    g.line("r3 — свой текст «ладненько» (не совпадает с вариантом): "
           + kit.dump(kit.answer(jp, version, "r3", 3, text="ладненько")))
    g.section("Состояние ответов до «Применить»")
    kit.states(g, jp)
    g.section("«Применить» (apply_answers)")
    kit.report(g, core.apply_answers(job))
    g.section("Стенограмма после «Применить»")
    g.line(kit.transcript_md(md))
    g.section("Состояние ответов после «Применить»")
    kit.states(g, jp)
    g.section("Повторная сборка: порция с местами r2 и r4")
    kit.report(g, _build(job, [_question("r2", ("вчера", ""), ("вечером", "вечером")),
                               _question("r4", ("завтра", "завтра"), ("как есть", ""))]))
    g.section("Карточки после повторной сборки")
    kit.cards(g, jp)
    g.line("r4 — вариант 1: " + kit.dump(kit.answer(jp, version, "r4", 4, option=0)))
    g.section("Полная пересборка при ответе, ждущем «Применить» (rebuild=true)")
    g.line(_refusal(_build, job, None, True))
    g.section("Повторное «Применить»")
    kit.report(g, core.apply_answers(job))
    g.section("«Применить» ещё раз без новых ответов")
    kit.report(g, core.apply_answers(job))
    g.section("Стенограмма в конце")
    g.line(kit.transcript_md(md))
    g.section("Места в конце")
    kit.places(g, jp)
    g.section("Состояние ответов в конце")
    kit.states(g, jp)
    g.section("Полная пересборка, когда ждущих ответов нет (rebuild=true, место r2)")
    # Э292-3: так задумано (решение владельца 30.11.2026 «Оставить как есть»)
    g.line("(известное поведение, описано в docs/guide-cards.md: полная пересборка не переносит отмену внесённых "
           "ответов — так задумано в PR 17-Б, последствие названо владельцу в вопросе В-4; число — undo_lost)")

    kit.report(g, _build(job, [_question("r2", ("вчера", ""), ("вечером", "вечером"))], True))
    kit.cards(g, jp)
    kit.states(g, jp)
    return g.text()


# ---------- S05: ответ после смены слов места ----------
def s05(ctx):
    g = Golden("S05", "Ответы после смены слов места: правка между сборкой пакета и «Применить»", human=True)
    g.roots.append(ctx.root)
    jp, md, job = _cards_record(ctx, "s05")
    rep = _build(job, [_question("r1", ("пошли", ""), ("шли", "шли")),
                       _question("r2", ("вчера", ""), ("вчера вечером", "вчера вечером")),
                       _question("r3", ("ладно", "ладно"), ("как есть", "")),
                       _question("r4", ("завтра", "завтра"), ("как есть", ""))])
    version = rep["version"]
    g.section("Карточки")
    kit.cards(g, jp)
    g.section("Ответы человека")
    g.line("r1 — свой текст из двух слов «вот шли»: " + kit.dump(kit.answer(jp, version, "r1", 1, text="вот шли")))
    g.line("r2 — вариант 2 (два слова вместо одного): " + kit.dump(kit.answer(jp, version, "r2", 2, option=1)))
    g.line("r3 — вариант 1: " + kit.dump(kit.answer(jp, version, "r3", 3, option=0)))
    g.line("r4 — вариант 1: " + kit.dump(kit.answer(jp, version, "r4", 4, option=0)))
    g.section("Правки между сборкой и «Применить»")
    g.line("человек правит слово места r3 («ладна» → «ладненько»): "
           + kit.dump(_refusal(core.edit_span, job, 2.8, 3.3, "ладненько", "", "", "human")))
    g.line("агент правит слово вне мест («тогда» → «тогда-то»): "
           + kit.dump(_refusal(core.edit_span, job, 3.4, 4.0, "тогда-то", "", "", "claude")))
    g.section("Состояние ответов до «Применить»")
    kit.states(g, jp)
    g.section("«Применить»")
    kit.report(g, core.apply_answers(job))
    g.section("Стенограмма после")
    g.line(kit.transcript_md(md))
    g.section("Места после")
    kit.places(g, jp)
    g.section("Состояние ответов после")
    kit.states(g, jp)
    g.section("Журнал правок")
    kit.edits(g, jp)
    _stale_pack_part(g, ctx)
    return g.text()


def _stale_pack(jp):
    """Пакет как у перенесённой записи (AMD-3): карточки собраны по версии стенограммы 0, такой в базе нет; слова
    мест при этом прежние. Тот же приём, что `tests/test_cards_ui_buttons.stale`."""
    state = P.answers_state(jp)
    state["manifest"]["source_revision"] = 0
    for item in state["manifest"]["items"]:
        item.pop("source_revision", None)
    P._write_answers(jp, state)


def _stale_pack_part(g, ctx):
    """AMD-3: исходная версия стенограммы карточки недоступна, слова места не менялись -> «Применить» отказывает с
    шагом, дособирание обновляет карточку по нынешней версии, ответ на новую редакцию вносится."""
    jp, md, job = _cards_record(ctx, "s05-stale")
    questions = [_question("r4", ("завтра", "завтра"), ("как есть", ""))]
    version = _build(job, questions)["version"]
    _stale_pack(jp)
    g.section("Вторая запись: карточка r4 собрана по версии стенограммы, которой нет в базе (AMD-3), слова те же")
    g.line("card_conditions: " + kit.dump(P.card_conditions(jp)))
    g.line("r4 — вариант 1: " + kit.dump(kit.answer(jp, version, "r4", 11, option=0)))
    g.line("предпросмотр (answer_guard): "
           + kit.dump(P.answer_guard(jp, md, "r4", {"kind": "free", "text": "завтра"})))
    g.section("«Применить» при недоступной исходной версии")
    kit.report(g, core.apply_answers(job))
    g.section("Стенограмма после отказа")
    g.line(kit.transcript_md(md))
    g.section("Дособирание той же карточки (build_review_pack)")
    rep = _build(job, questions)
    kit.report(g, rep)
    g.line("card_conditions: " + kit.dump(P.card_conditions(jp)))
    kit.cards(g, jp)
    g.line("r4 — вариант 1 на новой редакции: "
           + kit.dump(kit.answer(jp, rep.get("version") or version, "r4", 12, option=0,
                                 rev=P.card_rev(next(i for i in P.manifest(jp)["items"] if i["id"] == "r4")))))
    g.section("«Применить» после дособирания")
    kit.report(g, core.apply_answers(job))
    g.section("Стенограмма в конце (вторая запись)")
    g.line(kit.transcript_md(md))
    g.section("Состояние ответов в конце (вторая запись)")
    kit.states(g, jp)


# ---------- S06: правка агента против решения человека; соседние карточки ----------
def s06(ctx):
    g = Golden("S06", "Правка агента против решения человека; карточка противоречия; соседние карточки (Н-9)",
               human=True)
    g.roots.append(ctx.root)
    # пропуск r5 вплотную к первому слову Бориса «ну» (2,5 с): ответ «Вот.Ну» без пробела после точки — «Вот.» и
    # «Ну»; «Ну» уже стоит в стенограмме у края паузы и второй раз не вписывается (Н-9, PR Б: «Вот.Ну Ну»)
    gap = dict(place("r5", "Борис", "", 2.0, 2.5, ("missed",)), gap=[2.0, 2.5])
    jp, md, job = _cards_record(ctx, "s06", [gap])
    rep = _build(job, [_question("r1", ("пошли", ""), ("шли", "шли")),
                       _question("r2", ("вчера", ""), ("вечером", "вечером")),
                       _question("r3", ("ладно", "ладно"), ("как есть", "")),
                       _question("r5", ("Оставить как есть", ""))])
    version = rep["version"]
    g.section("Карточки")
    kit.cards(g, jp)
    g.section("Решения человека: r1 — вариант «шли»; соседние места r2, r3 и пропуск r5 — свой текст")
    g.line("r1: " + kit.dump(kit.answer(jp, version, "r1", 1, option=1)))
    g.line("r2 «вчера вечером.»: " + kit.dump(kit.answer(jp, version, "r2", 2, text="вчера вечером.")))
    g.line("r3 «Ну ладно»: " + kit.dump(kit.answer(jp, version, "r3", 3, text="Борис: ну ладно")))
    g.line("r5 «Борис: Вот.Ну» (без пробела после точки): "
           + kit.dump(kit.answer(jp, version, "r5", 4, text="Борис: Вот.Ну")))
    g.section("«Применить»")
    kit.report(g, core.apply_answers(job))
    g.section("Стенограмма после решений человека")
    g.line(kit.transcript_md(md))
    g.section("Агент правит слово, решённое человеком (edit_span by=claude)")
    contra = _refusal(core.edit_span, job, 0.5, 0.8, "пошли", "", "так распознано", "claude")
    g.line(kit.dump(contra))
    g.section("Правка без автора")
    g.line(kit.dump(_refusal(core.edit_span, job, 5.3, 6.0, "завтра", "", "", None)))
    g.section("Агент правит место, которого человек не касался (r4)")
    g.line(kit.dump(_refusal(core.edit_span, job, 5.3, 6.0, "завтра", "", "", "claude")))
    g.section("Карточки после правок агента")
    kit.cards(g, jp)
    g.section("Состояние ответов")
    kit.states(g, jp)
    cid = contra.get("contradiction") if isinstance(contra, dict) else None
    card = next((it for it in P.manifest(jp)["items"] if it["id"] == cid), None)
    keep = next((n for n, o in enumerate((card or {}).get("options") or [])
                 if o["label"].startswith("Оставить подтверждённое")), None)
    g.section("Человек на карточке противоречия: «Оставить подтверждённое» → «Применить»")
    if keep is None:
        g.line("(карточки противоречия с вариантом «Оставить подтверждённое» нет)")
    else:
        g.line(kit.dump(kit.answer(jp, version, cid, 5, option=keep, rev=P.card_rev(card))))
        kit.report(g, core.apply_answers(job))
    g.section("Человек правит место, которое правил агент (edit_span by=human)")
    g.line(kit.dump(_refusal(core.edit_span, job, 5.3, 6.0, "послезавтра", "", "", "human")))
    g.section("Стенограмма в конце")
    g.line(kit.transcript_md(md))
    g.section("Места в конце")
    kit.places(g, jp)
    g.section("Журнал правок")
    kit.edits(g, jp)
    return g.text()


# ---------- S17: путь человека по странице карточек ----------
class _Page:
    """Страница карточек (`review_page.py`) отдельным процессом на 127.0.0.1, как её запускает start_review_page;
    папка данных процесса — та же, что у сценария."""

    def __init__(self, ctx, jp, md, data_dir):
        status = ctx.root / "page-status.json"
        temp = ctx.root / "page-temp"
        temp.mkdir()
        env = dict(os.environ, RUS_TRANSCRIBER_DATA=str(data_dir), TEMP=str(temp), TMP=str(temp),
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
        # та же подмена нарезки клипов, что в сценарии (карточки, которые страница ставит после «Применить»)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import kit, review_page; "
                "review_page.P.cut_clip = kit.fake_cut_clip; "
                "sys.argv = ['review_page.py', sys.argv[2], '--status', sys.argv[3], '--markdown', sys.argv[4], "
                "'--port', '19470']; review_page.main()")
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(kit.HERE), str(jp), str(status), str(md)],
            cwd=str(kit.PROJECT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ctx.addCleanup(self.stop)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if status.exists():
                try:
                    url = json.loads(status.read_text(encoding="utf-8")).get("url")
                except (OSError, ValueError):
                    url = None
                if url:
                    rest = url.split("://", 1)[1]
                    hostport, _, path = rest.partition("/")
                    self.port, self.prefix = int(hostport.rsplit(":", 1)[1]), "/" + path
                    return
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        raise RuntimeError("страница карточек не запустилась")

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)

    def request(self, path, method="GET", body=None, headers=None, absolute=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            heads = dict(headers or {})
            if method == "POST":
                heads.setdefault("Origin", f"http://127.0.0.1:{self.port}")
                heads.setdefault("Content-Type", "application/json")
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if isinstance(body, dict) else body
            conn.request(method, path if absolute else self.prefix + path, body=data, headers=heads)
            resp = conn.getresponse()
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()

    def json(self, path, method="GET", body=None):
        status, raw, _ = self.request(path, method, body)
        try:
            return status, json.loads(raw.decode("utf-8"))
        except ValueError:
            return status, raw.decode("utf-8", "replace")


def s17(ctx):
    g = Golden("S17", "Путь человека по странице карточек на 127.0.0.1: страница, клип, ответ, «Применить»",
               human=True)
    g.roots.append(ctx.root)
    data_dir = ctx.root / "data"
    kit.isolated_db(ctx, data_dir)
    jp, md, job = _cards_record(ctx, "s17")
    rep = _build(job, [_question("r1", ("пошли", ""), ("шли", "шли")),
                       _question("r3", ("ладно", "ладно"), ("как есть", "")),
                       _question("r4", ("завтра", "завтра"), ("как есть", ""))])
    version = rep["version"]
    page = _Page(ctx, jp, md, data_dir)
    g.section("Страница")
    status, body, heads = page.request("")
    g.line(f"GET страницы: {status}, {heads.get('content-type')}, "
           f"сценарий страницы на месте: {'да' if b'api/answers' in body else 'нет'}")
    g.line(f"GET страницы без адреса сессии: {page.request('/', absolute=True)[0]}")
    status, man = page.json("manifest.json")
    g.line(f"GET manifest.json: {status}, карточек {len(man.get('items') or [])}, "
           f"версия совпадает с собранной: {'да' if man.get('version') == version else 'нет'}")
    g.section("Звук карточек")
    for it in man.get("items") or []:
        status, clip, heads = page.request(it["clip"]) if it.get("clip") else (None, b"", {})
        # длина клипа детерминирована (WAV-вырезка подменённой нарезки): усечённый клип или неверный размер
        # в Content-Range меняют эталон
        g.line(f"{it['id']}: клип {it.get('clip') and 'есть' or 'нет'}; GET {status}, {heads.get('content-type')}, "
               f"{len(clip)} байт, Content-Length: {heads.get('content-length')}, "
               f"длительность по заголовку: {kit.wav_seconds(clip)} с, Accept-Ranges: {heads.get('accept-ranges')}")
        if it.get("clip"):
            status, part, heads = page.request(it["clip"], headers={"Range": "bytes=0-43"})
            g.line(f"   Range 0-43: {status}, {len(part)} байт, Content-Range: {heads.get('content-range')}; "
                   f"начало совпадает: {'да' if clip[:44] == part else 'нет'}")
            tail = len(clip) - 100
            status, part, heads = page.request(it["clip"], headers={"Range": f"bytes={tail}-"})
            g.line(f"   Range с {tail} до конца: {status}, {len(part)} байт, Content-Range: "
                   f"{heads.get('content-range')}; конец совпадает: {'да' if clip[tail:] == part else 'нет'}")
            status, _, heads = page.request(it["clip"], headers={"Range": f"bytes={len(clip) + 10}-"})
            g.line(f"   Range за концом файла: {status}, Content-Range: {heads.get('content-range')}")
    g.section("Ответы со страницы")
    # Р4: участник — как на странице: выбранный в «Кто отвечает?», по умолчанию пользователь установки из api/answers
    who = (page.json("api/answers")[1] or {}).get("default_participant")
    g.line("r1 — вариант 2: " + kit.dump(page.json("api/answer", "POST",
                                                   {"id": "r1", "version": version, "option": 1,
                                                    "place_uid": kit.place_uid(jp, "r1"), "participant": who})))
    g.line("r3 — свой текст «ладненько» (не совпадает с вариантом): "
           + kit.dump(page.json("api/answer", "POST", {"id": "r3", "version": version, "text": "ладненько",
                                                       "place_uid": kit.place_uid(jp, "r3"), "participant": who})))
    g.line("r4 — вариант 1: " + kit.dump(page.json("api/answer", "POST",
                                                   {"id": "r4", "version": version, "option": 0,
                                                    "place_uid": kit.place_uid(jp, "r4"), "participant": who})))
    g.line("ответ со старой версией пакета: " + kit.dump(page.json("api/answer", "POST",
                                                                   {"id": "r1", "version": "old", "option": 0,
                                                                    "place_uid": kit.place_uid(jp, "r1"), "participant": who})))
    status, view = page.json("api/answers")
    g.line(f"GET api/answers: {status}")
    view = view if isinstance(view, dict) else {}
    for aid, row in sorted((view.get("answers") or {}).items()):
        g.line(f"   ответ {aid}: " + kit.dump({k: row.get(k) for k in ("kind", "option", "text", "version")
                                               if row.get(k) is not None}))
    g.line("   answer_states: " + kit.dump(view.get("answer_states")))
    g.line("   card_conditions: " + kit.dump(view.get("card_conditions")))
    g.line("   heard_ids: " + kit.dump(view.get("heard_ids")) + f"; pack_rev: {view.get('pack_rev')}; "
           f"версия пакета совпадает: {'да' if view.get('pack_version') == version else 'нет'}")
    g.section("Список перед «Применить» (api/plan)")
    status, plan = page.json("api/plan", "POST", {"version": version})
    g.line(f"{status}")
    if isinstance(plan, dict):
        kit.report(g, plan)
    else:
        g.line(plan)
    g.section("«Применить» на странице (api/apply)")
    # метки мест — из списка перед «Применить», как их отправляет страница (блок Р, OR-1)
    status, applied = page.json("api/apply", "POST", {"version": version, "participant": who,
                                                      "seen": (plan if isinstance(plan, dict) else {}).get("labels") or {}})
    g.line(f"{status}")
    kit.report(g, applied)
    g.section("Стенограмма после")
    g.line(kit.transcript_md(md))
    g.section("Состояние ответов после")
    kit.states(g, jp)
    return g.text()


SCENARIOS = {"S01": s01, "S04": s04, "S05": s05, "S06": s06, "S17": s17}

import scenarios_files  # noqa: E402
import scenarios_voices  # noqa: E402

SCENARIOS.update({"S07": scenarios_files.s07, "S15": scenarios_files.s15, "S02": scenarios_voices.s02, "S08": scenarios_voices.s08,
                    "S10": scenarios_voices.s10, "S14": scenarios_voices.s14})
SCENARIOS = dict(sorted(SCENARIOS.items()))


def render(sid):
    """Текст эталона сценария `sid`, построенный текущим кодом."""
    ctx = kit.Ctx(sid)
    try:
        ctx.enter(kit.clips_cut())          # клипы режет подмена на весь сценарий: результат не зависит от ffmpeg
        return SCENARIOS[sid](ctx)
    finally:
        ctx.close()
