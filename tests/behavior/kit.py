"""Общие части эталонных сценариев поведения (план правил кодом, часть Б; шаг Ш-0б).

Эталон — выдача человеку и агенту текстом (`tests/behavior/golden/<ID>.txt`): стенограмма, места для разбора,
карточки, состояние ответов, итог «Применить», ответы на границе. Внутренности (идентификаторы, версии пакета,
время записи, пути) заменяются метками, порядок ключей внутренних JSON не фиксируется (Б.3).

Модуль импортирует программу. Папку данных (`RUS_TRANSCRIBER_DATA`) до импорта задаёт тот, кто его загружает:
`tests/test_behavior_golden.py` или `tests/behavior/render.py`. Запись каждого сценария — своя временная папка и
своя база (`db_record.isolate`); звук — синтетический тон (`wave`), модели подменены, сети нет."""
import contextlib
import io
import json
import math
import re
import shutil
import struct
import sys
import tempfile
import wave
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
PROJECT = TESTS.parent
for _p in (PROJECT, TESTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import db_record as DB  # noqa: E402
import paths  # noqa: E402
import review_pack as P  # noqa: E402

GOLDEN = HERE / "golden"
RATE = 8000                                   # частота синтетического звука: клипы малы, нарезка быстра


class Ctx:
    """Песочница одного сценария: временная папка и уборка (интерфейс `addCleanup`, как у TestCase, — его ждёт
    `db_record.isolate`). Пути песочницы в эталон не попадают (`Golden.text`)."""

    def __init__(self, sid):
        self._stack = contextlib.ExitStack()
        self.root = Path(tempfile.mkdtemp(prefix=f"behavior-{sid.lower()}-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def addCleanup(self, fn, *args, **kwargs):  # noqa: N802 — имя как у unittest.TestCase
        self._stack.callback(fn, *args, **kwargs)

    def enter(self, cm):
        return self._stack.enter_context(cm)

    def close(self):
        self._stack.close()


def tone(path, seconds):
    """Синтетический звук: тон 440 Гц, моно, 16 бит."""
    frames = int(seconds * RATE)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / RATE)))
                               for i in range(frames)))


def fake_cut_clip(src, start, stop, out):
    """Подмена нарезки клипа (ffmpeg в CI нет): тот же отрезок, что у `review_pack.cut_clip` (запас до и после
    места уже в start/stop), вырезается из синтетического WAV и пишется как есть. Кодирование mp3 не проверяется."""
    s = max(0.0, start)
    with wave.open(str(src), "rb") as r:
        rate, total = r.getframerate(), r.getnframes()
        a, b = int(s * rate), min(total, int(stop * rate))
        r.setpos(a)
        data = r.readframes(max(0, b - a))
        params = r.getparams()
    with wave.open(str(out), "wb") as w:
        w.setparams(params)
        w.writeframes(data)
    return s


def clip_seconds(path):
    with wave.open(str(path), "rb") as r:
        return r.getnframes() / r.getframerate()


def wav_seconds(raw):
    """Длительность клипа по заголовку WAV (байты ответа страницы), до 0,01 с; не WAV — «не читается»."""
    try:
        with wave.open(io.BytesIO(raw), "rb") as r:
            return f"{r.getnframes() / r.getframerate():.2f}"
    except (wave.Error, EOFError, ZeroDivisionError):
        return "не читается"


def record(ctx, data, name, seconds):
    """Запись в базе сценария рядом с синтетическим звуком -> (jp, md, job): `job` — ссылка `recording:<id>`,
    которую принимают функции `core` (как инструменты MCP)."""
    audio = ctx.root / f"{name}.wav"
    tone(audio, seconds)
    jp, md, rid = DB.new_record(ctx, data, ctx.root, name)
    return jp, md, f"recording:{rid}"


def clips_cut():
    """Нарезка клипов подменой на время сборки пакета."""
    return mock.patch.object(P, "cut_clip", side_effect=fake_cut_clip)


def word(w, s, e, c=0.9):
    return {"w": w, "s": s, "e": e, "c": c}


def segment(speaker, label, words):
    return {"start": words[0]["s"], "end": words[-1]["e"], "label": label, "speaker": speaker,
            "text": " ".join(x["w"] for x in words), "words": words}


def place(pid, speaker, w, s, e, reasons=("conf",)):
    return {"id": pid, "status": "open", "text": w, "t": s, "t1": s, "t2": e, "speaker": speaker,
            "reasons": list(reasons)}


# ---------- нормализация ----------
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_PACK_VERSION = re.compile(r"\b\d{14}-[0-9a-f]{6}\b")
_ISO_TIME = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")
_HEX32 = re.compile(r"\b[0-9a-f]{32}\b")
_DAY_TIME = re.compile(r"\b\d{1,2}\.\d{2}(?:\.\d{4})? \d{1,2}:\d{2}\b")     # «29.11 15:58» на карточке противоречия
_WIN_PATH = re.compile(r"(?i)\b[a-z]:[\\/][^\s\"'`«»,;)]*")


def normalize(text, roots=()):
    """Метки вместо внутренностей: пути песочницы, идентификаторы, версия пакета, время, имена папок клипов."""
    for root in roots:
        for form in {str(root), str(root).lower(), str(root).replace("\\", "/"), str(root).lower().replace("\\", "/"),
                     json.dumps(str(root))[1:-1], json.dumps(str(root).lower())[1:-1]}:
            text = text.replace(form, "<папка>")
    text = _WIN_PATH.sub("<путь>", text)
    text = _UUID.sub("<id>", text)
    text = _PACK_VERSION.sub("<версия пакета>", text)
    text = _ISO_TIME.sub("<время>", text)
    text = _HEX32.sub("<hex>", text)
    text = _DAY_TIME.sub("<дата время>", text)
    return "\n".join(line.rstrip() for line in text.splitlines())


def dump(value):
    """Значение внутреннего JSON одной строкой: порядок ключей не фиксируется (sort_keys); строка — как есть."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


class Golden:
    """Текст эталона: заголовок (ID, название, метка Ч — изменение «у человека», Б.6) и разделы."""

    def __init__(self, sid, title, human):
        self.lines = [f"# {sid} — {title}" + (" [Ч]" if human else "")]
        self.roots = []

    def section(self, name):
        self.lines += ["", f"## {name}", ""]

    def line(self, text=""):
        self.lines.extend(str(text).splitlines() or [""])

    def text(self):
        out = normalize("\n".join(self.lines), self.roots)
        return re.sub(r"\n{3,}", "\n\n", out).strip("\n") + "\n"


# ---------- выдача человеку и агенту ----------
_ANCHOR = re.compile(r'^<a id="[^"]*"></a>$')
_MD_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|<>~])")


def transcript_md(md):
    """Файл стенограммы, как его читает человек: разделы «Текст» и «Сомнения» (заголовок с номерами ревизий,
    путями и временем сборки не входит), без якорей реплик и экранирования Markdown."""
    text = Path(md).read_text(encoding="utf-8")
    body = text.split("\n## Текст\n", 1)[1] if "\n## Текст\n" in text else text
    rows = [_MD_ESCAPE.sub(r"\1", line) for line in body.splitlines() if not _ANCHOR.match(line.strip())]
    return "\n".join(rows).strip("\n")


def transcript_agent(job):
    """Что агент получает от read_transcript: реплики с ⟦…⟧ у нерешённых мест."""
    import core
    return core.read_transcript(job).strip("\n")


def places(g, jp):
    """Места для разбора из записи: порядок, причины, время до 0,1 с, говорящий, слова, состояние."""
    import transcript
    rows = transcript.load(jp).get("review") or []
    if not rows:
        g.line("(мест нет)")
    for it in rows:
        t1, t2 = it.get("t1", it.get("t")), it.get("t2", it.get("t"))
        g.line(f"{it['id']}  {float(t1):.1f}–{float(t2):.1f}  [{','.join(it.get('reasons') or [])}]  "
               f"{it.get('speaker') or '—'}  «{it.get('text') or ''}»  {it.get('status') or 'open'}"
               + (f"  ({it['note']})" if it.get("note") else ""))


def cards(g, jp):
    """Карточки пакета, как их получает страница: вопрос, варианты, клип, реплика с местом."""
    man = P.manifest(jp) or {}
    items = man.get("items") or []
    if not items:
        g.line("(пакета нет)")
    for n, it in enumerate(items, 1):
        opts = "; ".join(f"{k}) {o.get('label')}" for k, o in enumerate(it.get("options") or [], 1))
        clip = "нет"
        if it.get("clip"):
            path = P.pack_dir(jp) / it["clip"]
            clip = (f"{clip_seconds(path):.1f} с, место {it.get('clip_t1')}–{it.get('clip_t2')} с клипа"
                    if path.is_file() else "файла нет")
        g.line(f"{n}. {it['id']} (ред. {P.card_rev(it)}): {it.get('question')}")
        g.line(f"   варианты: {opts or '—'}")
        g.line(f"   реплика: {it.get('reply') or '—'}")
        g.line(f"   клип: {clip}")


def states(g, jp):
    """Состояние ответов, которое показывает страница (`answer_states`)."""
    view = P.answer_states(jp)
    if not view:
        g.line("(ответов нет)")
    for aid in sorted(view, key=lambda a: (view[a].get("card") or 0, a)):
        v = view[aid]
        g.line(f"{aid} (карточка {v.get('card')}): {v.get('state')} — {v.get('why')}")


_DROP = {"pack", "json", "markdown", "manifest", "job_json", "conspects", "outcomes"}


def report(g, rep):
    """Ответ программы (отчёт `core` — то, что инструмент MCP отдаёт агентом JSON): исходы ответов построчно,
    остальные непустые поля по алфавиту, без путей."""
    if isinstance(rep, str):
        g.line(rep)
        return
    for row in rep.get("outcomes") or []:
        g.line(f"{row.get('id')} (карточка {row.get('card')}): {row.get('outcome')} — {row.get('why')}")
        for key in ("detail", "warnings"):
            if row.get(key):
                g.line(f"   {key}: {dump(row[key])}")
    for key in sorted(rep):
        if key in _DROP or rep[key] in (None, [], {}, "", 0, False):
            continue
        g.line(f"{key}: {dump(rep[key])}")


def edits(g, jp):
    """Журнал правок стенограммы: кто правил (by), отрезок, что стало."""
    import transcript
    rows = transcript.load(jp).get("edits") or []
    if not rows:
        g.line("(правок нет)")
    for e in rows:
        keep = {k: e[k] for k in sorted(e) if k not in ("ts", "time", "at", "id", "edit_id", "word_ids",
                                                       "operation_id", "revision")}
        g.line(dump(keep))


def place_uid(jp, aid):
    """Код места из показанной карточки (блок Р, SV-1) — его отправляет страница с каждым ответом."""
    return next((it for it in (P.manifest(jp) or {}).get("items") or [] if it.get("id") == aid), {}).get("place_uid")


def answer(jp, version, aid, ts, **row):
    """Ответ человека со страницы карточек (как `review_page`: POST api/answer)."""
    return P.add_answers(jp, [{"id": aid, "version": version, "ts": f"2026-11-29T10:00:{ts:02d}",
                               "place_uid": place_uid(jp, aid), **row}], "local", trusted_actor="human")


def isolated_db(ctx, data_dir):
    """База в папке данных `data_dir` (её прочтёт и страница в отдельном процессе)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    ctx.enter(mock.patch.object(paths, "STATE_DB", data_dir / "state.sqlite3"))
