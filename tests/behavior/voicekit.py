"""Голоса в песочнице эталонного сценария: профиль группы, звук с известными говорящими, подменённая модель
отпечатков (`FakeEmbedder`) и запуск настоящего `worker.main` (план правил кодом, часть Б; для S02, S08, S10, S14).

Подменяется только то, чего в CI нет: разметка pyannote (`worker.diarize`), чтение звука ffmpeg (`worker.load_audio`),
модели распознавания (`backends.make_asr`) и модель отпечатков (`voices.Embedder`). Остальное — настоящий код:
профиль и настройки группы на диске, сопоставление голосов, опоры голоса, автопополнение профиля, пословная
обработка, запись в базу, стенограмма и места для разбора.

Как устроено:
- Сценарий выполняется в отдельном процессе песочницы (`sandboxed.py`): папка данных, TEMP/TMP и рабочий каталог
  заданы окружением до первого импорта программы, поэтому все её пути — в песочнице, что бы ни было загружено в
  процессе тестов. Метод теста — `@sandboxed.in_sandbox`, текст эталона — `sandboxed.call(__file__, "функция")`.
- `World(ctx, group)` — голоса и записи сценария в этом процессе (вне песочницы — ошибка); база, группы и
  задачи — в папке данных песочницы.
- `world.voice(name, like=None, sim=None)` — вектор голоса: свой базисный вектор или похожий на другой голос
  с заданным сходством (тёзка, «уплывший» голос).
- `world.recording(name, turns)` — запись: реплики `Turn(s, e, voice, label, text)`; `voice` — кто говорит на
  самом деле (по нему считает `FakeEmbedder`), `label` — что скажет разметка pyannote. Звук — тон в репликах,
  тишина между ними (16 кГц для программы и WAV рядом для страницы карточек).
- `world.vocab(...)`, `world.profile({...})` — словарь и голосовой профиль группы.
- `world.run(rec, "--names", "Анна,Борис", "--group", world.group)` — `worker.main` с аргументами командной
  строки как есть (группу помощник не дописывает) -> `Run`: ссылка `recording:<id>`, итог задачи, качество, вызов
  разметки (границы числа голосов), файлы стенограммы, группа, которую взял worker.
- `world.profile_lines()`, `world.snapshot()`/`changed()` — профиль текстом для эталона и «voices.json изменён».
- `world.launched(core.start_transcription, …)` — аргументы worker, которые поставил бы настоящий запуск
  (`core.launch` подменён); их можно передать в `world.run`.
- `confirm_names(run, {...})` — подписать метки именами ядром `rename_speakers` (`transcript.rename`).
- `speakers_line(run)` — реплики стенограммы: время, говорящий, [метка], текст.

Отпечаток отрезка — сумма голосов, звучащих в нём, с весом по длительности, нормированная; отрезок короче
`min_len` или в тишине — None, как у настоящей модели. Модуль импортирует программу: загружать его только
в процессе песочницы."""
import contextlib
import hashlib
import io
import json
import math
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

import kit
import db_record as DB
import paths
import sandboxed

SR = 16000
DIM = 16                       # размер синтетического отпечатка: до 16 независимых голосов в сценарии

Turn = namedtuple("Turn", "s e voice label text", defaults=(None,))
Turn.__doc__ = ("Реплика: время, кто говорит (голос), метка разметки pyannote (SPEAKER_00…), слова через пробел. "
                "Без текста — связная речь без пауз (`FILLER`, `WORDS_PER_SEC` слов в секунду): её отрезки годятся для "
                "обучения профиля. Редкие слова с паузами больше 0,5 с профиль не учит (voices.LEARN_MAX_GAP).")
FILLER = ("мы сегодня обсуждаем план на неделю и потом решим что делать дальше с этим вопросом").split()
WORDS_PER_SEC = 2.5


class Recording:
    """Синтетическая запись: файл `path` (WAV для страницы), массив `audio` для программы и реплики."""

    def __init__(self, name, path, audio, turns):
        self.name, self.path, self.audio, self.turns = name, path, audio, list(turns)

    def words(self):
        """[(начало, конец, слово)] — слова реплик, равномерно по длительности реплики."""
        out = []
        for t in self.turns:
            items = t.text.split() if t.text is not None else                 [FILLER[k % len(FILLER)] for k in range(max(1, round((t.e - t.s) * WORDS_PER_SEC)))]
            step = (t.e - t.s) / max(len(items), 1)
            for k, w in enumerate(items):
                out.append((round(t.s + k * step, 3), round(t.s + (k + 0.8) * step, 3), w))
        return out


class FakeEmbedder:
    """Вместо `voices.Embedder` (wespeaker pyannote). Конструктор — как у настоящего (`pipe`, `batch`); отпечаток
    отрезка вычисляется по репликам записи, которой принадлежит массив звука. Журнал — `World.embedded`."""
    world = None
    seconds = 0.0

    def __init__(self, pipe=None, batch=32):
        self.seconds = 0.0

    def spans(self, audio, spans, cap=None, min_len=None, progress=None):
        import voices
        cap = voices.CAP if cap is None else cap
        min_len = voices.MIN_EMB if min_len is None else min_len
        rec, offset = self.world.locate(audio)
        out = []
        for s, e in spans:
            s, e = s + offset, e + offset
            if e - s < min_len:
                out.append(None)
                continue
            if e - s > cap:
                mid = (s + e) / 2
                s, e = mid - cap / 2, mid + cap / 2
            acc = np.zeros(DIM)
            for t in rec.turns:
                overlap = min(e, t.e) - max(s, t.s)
                if overlap > 0:
                    acc += overlap * self.world.voice(t.voice)
            n = float(np.linalg.norm(acc))
            out.append((acc / n).astype(np.float32) if n > 0 else None)
        self.world.embedded.append((rec.name, len(spans)))
        if progress:
            progress(len(spans), len(spans))
        return out


class _Result(SimpleNamespace):
    pass


class FakeASR:
    """Модель распознавания со временами слов (вместо GigaAM): слова записи, попавшие в кусок звука."""

    def __init__(self, world, name, low=()):
        self.world, self.name, self.model_name, self.low = world, name, "synthetic-" + name, set(low)

    def transcribe_timestamped(self, pieces, progress=None, diagnostics=None):
        out = []
        for i, piece in enumerate(pieces):
            rec, offset = self.world.locate(piece)
            end = offset + len(piece) / SR
            toks = [(" " + w, round(s - offset, 3)) for s, e, w in rec.words() if offset <= (s + e) / 2 < end]
            if diagnostics is not None:
                diagnostics.append({"index": i, "samples": len(piece), "state": "ok",
                                    "attempts": [{"result": "ok", "batch": [i]}]})
            out.append(_Result(tokens=[t for t, _ in toks], timestamps=[s for _, s in toks],
                               logprobs=[-1.0 if t.strip() in self.low else -0.05 for t, _ in toks],
                               text="".join(t for t, _ in toks)))
        if progress:
            progress(len(pieces), len(pieces))
        return out


class _Segment:
    def __init__(self, start, end):
        self.start, self.end = start, end


class _Annotation:
    def __init__(self, raw):
        self.raw = list(raw)

    def itertracks(self, yield_label=True):
        for s, e, lbl in self.raw:
            yield _Segment(s, e), None, lbl


Run = namedtuple("Run", "job status quality diarize jp md argv log group")
Run.__doc__ = ("Итог `World.run`: `job` — `recording:<id>` (принимают функции `core`), `status` — данные задачи, "
               "`quality` — сведения worker о голосах, `diarize` — с какими границами вызвана разметка, "
               "`jp`/`md` — выгрузки стенограммы, `argv` — аргументы worker, `log` — его вывод (ход, журнал), "
               "`group` — группа, которую worker записал в стенограмму.")


class World:
    """Голоса и записи одного сценария. Работает только в процессе песочницы (`sandboxed.in_sandbox`,
    `sandboxed.call`): там папка данных (`RUS_TRANSCRIBER_DATA`), TEMP/TMP и рабочий каталог заданы окружением до
    первого импорта программы, поэтому все пути программы и их копии в модулях — в песочнице (T296-5…7). Записи
    сценария — в `ctx.root` (внутри временной папки песочницы)."""

    def __init__(self, ctx, group="g"):
        import tempfile
        import settings
        box = sandboxed.root()
        self.data, self.temp = box / "data", box / "temp"
        for got, want, what in ((paths.DATA_DIR, self.data, "папка данных"),
                                (tempfile.gettempdir(), self.temp, "временная папка")):
            if Path(got).resolve() != want.resolve():
                raise AssertionError(f"{what} процесса — {got}, а не песочница {want}: World — только в процессе "
                                     f"песочницы (tests/behavior/sandboxed.py)")
        self.ctx, self.group = ctx, group
        self.root = Path(ctx.root)
        self.recordings, self.embedded, self._vectors = {}, [], {}
        for folder in (paths.GROUPS, paths.JOBS, paths.BENCH):
            folder.mkdir(parents=True, exist_ok=True)
        DB.open_db().close()
        ctx.enter(mock.patch.object(settings, "recording_backend", return_value="sqlite"))

    # ---------- голоса и записи ----------
    def voice(self, name, like=None, sim=None):
        """Вектор голоса `name`. Первый вызов с `like` и `sim` задаёт голос, похожий на `like` со сходством `sim`
        (`like` создаётся раньше, если его ещё нет: у каждого голоса своя координата, T296-2). Повторный вызов с
        другим `like`/`sim` — ошибка: голос уже задан."""
        if (like is None) != (sim is None) or (sim is not None and not -1.0 <= sim <= 1.0):
            raise ValueError("like и sim задаются вместе, сходство от −1 до 1")
        if name in self._vectors:
            if like is not None and abs(float(self._vectors[name] @ self.voice(like)) - sim) > 1e-6:
                raise ValueError(f"голос {name} уже задан с другим сходством к {like}")
            return self._vectors[name]
        anchor = self.voice(like) if like is not None else None
        own = len(self._vectors)
        if own >= DIM:
            raise ValueError(f"больше {DIM} голосов в одном сценарии")
        base = np.zeros(DIM)
        base[own] = 1.0
        if anchor is not None:
            base = sim * anchor + math.sqrt(max(0.0, 1 - sim * sim)) * base
        self._vectors[name] = base / np.linalg.norm(base)
        return self._vectors[name]

    def recording(self, name, turns):
        turns = sorted(turns, key=lambda t: t.s)
        seconds = math.ceil(max(t.e for t in turns) + 1.0)
        audio = np.zeros(int(seconds * SR), dtype=np.float32)
        x = np.arange(len(audio)) / SR
        for t in turns:
            a, b = int(t.s * SR), int(t.e * SR)
            audio[a:b] = (0.3 * np.sin(2 * np.pi * 220 * x[a:b])).astype(np.float32)
        path = self.root / f"{name}.wav"
        kit.tone(path, seconds)
        rec = Recording(name, path, audio, turns)
        self.recordings[name] = rec
        return rec

    def locate(self, piece):
        """Запись и смещение (с) куска звука: кусок — срез массива записи (как режет программа)."""
        piece = np.asarray(piece)
        for rec in self.recordings.values():
            if np.shares_memory(piece, rec.audio):
                start = (piece.__array_interface__["data"][0] - rec.audio.__array_interface__["data"][0])
                return rec, start // rec.audio.itemsize / SR
        raise AssertionError("кусок звука не срез синтетической записи: программа скопировала звук — "
                             "поправьте voicekit.locate")

    def load_audio(self, src):
        src = Path(src).resolve()
        for rec in self.recordings.values():
            if rec.path.resolve() == src:
                return rec.audio
        raise FileNotFoundError(f"нет синтетической записи для {src.name}")

    # ---------- группа: словарь и профиль ----------
    def vocab(self, participants):
        """Словарь группы: {имя: пол 'f'/'m'}."""
        path = paths.vocab_path(self.group)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"group": self.group, "participants": [{"name": n, "gender": g} for n, g in participants.items()]}
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def profile(self, speakers):
        """Голосовой профиль группы: {имя: [(голос, секунд, из какой записи), …]} — вклады прежних записей
        (подтверждённые, текущей версии отбора). Голос — имя для `voice()`; запись — имя, не обязательно
        существующее. Сохраняется настоящим `voices.save_profile` и читается проверкой `voices.load_profile`."""
        import voices
        prof = voices.empty_profile()
        for name, parts in speakers.items():
            entry = prof["speakers"].setdefault(name, {"parts": {}})
            for voice_name, sec, source in parts:
                key = str((self.root / f"{source}.wav").resolve())
                entry["parts"][key] = {"vec": self.voice(voice_name).astype(np.float32), "sec": float(sec),
                                       "auto_sec": float(sec), "human_sec": 0.0, "from": f"{source}.transcript.json",
                                       "confirmed": True, "selection_version": voices.SELECTION_VERSION}
        path = voices.profile_path(self.group)
        voices.save_profile(path, prof)
        voices.load_profile(path)
        return path

    def profile_path(self):
        import voices
        return Path(voices.profile_path(self.group))

    def snapshot(self):
        p = self.profile_path()
        return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None

    def changed(self, before):
        return "да" if self.snapshot() != before else "нет"

    def profile_lines(self):
        """Профиль текстом: на имя — вклады (запись, секунды, чей голос по сходству), полнота; резервные копии."""
        import voices
        path = self.profile_path()
        if not path.exists():
            return ["профиля нет"]
        prof = voices.load_profile(path)
        lines = []
        for name in sorted(prof["speakers"]):
            for key, part in sorted(prof["speakers"][name]["parts"].items()):
                lines.append(f"{name}: из {Path(key).stem} — авто {part.get('auto_sec')} с, человек "
                             f"{part.get('human_sec')} с; голос {self.nearest(part['vec'])}")
        for key, names in sorted((prof.get("quarantine") or {}).items()):
            lines.append(f"карантин {Path(key).stem}: {', '.join(sorted(names))}")
        suff = voices.profile_sufficiency(prof, [])
        lines.append("полнота: " + "; ".join(f"{n} {v['verified_seconds']} с / {v['verified_recordings']} зап."
                                            for n, v in suff["speakers"].items()))
        backups = path.parent / "voice-backups"
        lines.append(f"резервных копий: {len(list(backups.glob('*.json'))) if backups.exists() else 0}")
        return lines

    def nearest(self, vec):
        vec = np.asarray(vec, dtype=float)
        best = max(self._vectors, key=lambda n: float(vec @ self._vectors[n]))
        return f"{best} {float(vec @ self._vectors[best]) / (np.linalg.norm(vec) or 1):.2f}"

    # ---------- запуск worker ----------
    def config(self, **extra):
        """Настройки задачи поверх настоящих умолчаний: подменённые модели, третья модель и эмоции выключены."""
        return {"pipeline": "words", "asr_model": "primary", "asr_backend": "onnx-cpu", "asr_device": "CPU",
                "asr_second_model": "second", "asr_third_mode": "off", "emotions": False, "interaction": False,
                "voices": True, **extra}

    def run(self, rec, *argv, low=(), cfg=None):
        """`worker.main` по записи `rec` с аргументами `argv` (например `--names`, `Анна,Борис`, `--group`, `g`).
        Аргументы передаются как есть: группу сценарий называет сам (`"--group", w.group`) или берёт из
        `launched` — помощник её не дописывает (T296-3). Какую группу worker взял — `Run.group`. -> Run."""
        import backends
        import tmpfiles
        import worker
        argv = list(argv)
        calls = {}
        raw = [(t.s, t.e, t.label) for t in rec.turns]

        def diarize(audio, num_speakers, token, conf, status, max_speakers=0, min_speakers=0):
            calls.update(num_speakers=num_speakers, max_speakers=max_speakers, min_speakers=min_speakers)
            return list(raw), {"synthetic": True}, object(), _Annotation(raw)

        def make_asr(conf):
            return FakeASR(self, conf.get("asr_model"), low=low), None

        statuses = []
        real_status = worker.Status

        def status(path):
            st = real_status(path)
            statuses.append(st)
            return st

        real_config = worker.load_config
        conf = self.config(**(cfg or {}))
        embedder = type("BoundFakeEmbedder", (FakeEmbedder,), {"world": self})
        meta = {"date_utc": "synthetic", "program": "synthetic", "packages": {}, "models": {}}
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                    (worker, "diarize", diarize), (worker, "load_audio", self.load_audio),
                    (worker, "Status", status), (worker, "wait_slot", lambda *a, **k: None),
                    (worker, "load_config", lambda: {**real_config(), **conf}),
                    (worker, "asr_run_metadata", lambda: meta), (backends, "make_asr", make_asr),
                    (tmpfiles, "sweep_stale", lambda *a, **k: None)):
                stack.enter_context(mock.patch.object(target, name, value))
            stack.enter_context(mock.patch("voices.Embedder", embedder))
            stack.enter_context(mock.patch.dict("os.environ", {"HF_TOKEN": "synthetic-token"}))
            stack.enter_context(mock.patch("sys.argv", ["worker.py", str(rec.path), *argv]))
            log = io.StringIO()                        # ход задачи и журнал worker — не в вывод тестов
            stack.enter_context(contextlib.redirect_stdout(log))
            stack.enter_context(contextlib.redirect_stderr(log))
            try:
                worker.main()
            except BaseException as ex:
                error = statuses[-1].data.get("error") if statuses else None
                raise AssertionError(f"worker упал: {type(ex).__name__}: {ex}; ошибка задачи: {error}\n"
                                     f"{log.getvalue()[-3000:]}") from ex
        data = statuses[-1].data
        if data.get("state") != "done":
            raise AssertionError(f"worker не закончил: {data.get('state')} {data.get('error')}\n"
                                 f"{log.getvalue()[-3000:]}")
        job = f"recording:{data['recording_id']}"
        import core
        jp, md = core.job_json(job)
        doc = load(jp)
        return Run(job, data, doc.get("quality") or {}, calls, jp, md, argv, log.getvalue(), doc.get("group"))

    def launched(self, start, *args, **kwargs):
        """Аргументы worker, с которыми запуск `start(*args, **kwargs)` (например `core.start_transcription`)
        поставил бы задачу: `core.launch` подменён, процесс не стартует. -> (аргументы, initial_state); аргументы
        передаются в `run(rec, *аргументы)` — так видно, что запуск передаёт worker и что worker из этого делает."""
        import core
        with mock.patch.object(core, "launch", return_value="job-synthetic") as launch:
            start(*args, **kwargs)
        if not launch.call_args:
            raise AssertionError("запуск не поставил задачу worker")
        script, argv, _src, _kind = launch.call_args.args
        if script != "worker.py":
            raise AssertionError(f"запущен {script}, а не worker.py")
        return list(argv), launch.call_args.kwargs.get("initial_state")


def confirm_names(run, names):
    """Подписать метки именами, как `rename_speakers` (его ядро `transcript.rename`; обёртка `server.py` с
    проверкой версии документа не вызывается). -> (данные стенограммы, неизвестные метки)."""
    import transcript
    return transcript.rename(run.jp, run.md, names)


def load(jp):
    """Данные стенограммы записи в базе (`transcript.load` по пути выгрузки, как читает программа)."""
    import transcript
    return transcript.load(jp)


def speakers_line(run):
    """Кто под именем, кто под меткой: реплики стенограммы по порядку — время, говорящий, [метка], текст."""
    data = load(run.jp)
    out = []
    for seg in data.get("segments", []):
        out.append(f"{seg['start']:.1f}–{seg['end']:.1f} {seg['speaker']} [{seg.get('label')}]: {seg.get('text')}")
    return out
