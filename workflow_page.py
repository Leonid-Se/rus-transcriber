"""Локальный экран обработки записи: запуск, состояние и результат без терминала.

Отдаёт workflow.html на секретном адресе (только 127.0.0.1) и принимает запросы к core.py:
запуск обработки, состояние и готовность, чтение стенограммы и конспектов (места свёртки
с прослушиванием по исходной ревизии — `api/conspect-audio/prepare` и `.../clip`), добровольные
уточнения, история ревизий с просмотром старой версии и возвратом как текущей, общий список
конфликтов файлов, изменённых вне программы (скачивание копии человека, сравнение и явная
замена файла версией программы после показа; правка в стенограмму не переносится), резерв
состояния БД. Сам выключается после --hours часов без запросов.

    python workflow_page.py [--port 8766] [--hours 6]
"""
import argparse
import contextlib
import html as html_lib
import json
import mimetypes
import secrets
import socket
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import paths  # noqa: E402,F401
import core  # noqa: E402
import core_screen  # noqa: E402  (список записей — напрямую, без переотдачи через core.py)
import llm_provider  # noqa: E402
import storage  # noqa: E402

SKELETON = ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            '<style>:root{color-scheme:light;padding-top:env(safe-area-inset-top,0px)}'
            'body{margin:0;font:14px system-ui,sans-serif}img{max-width:100%}'
            '[hidden]{display:none!important}</style></head><body>{BODY}</body></html>')
mimetypes.add_type("audio/mpeg", ".mp3")
MAX_BODY_BYTES = 64 * 1024
MAX_DRAIN_BYTES = 1024 * 1024   # отказанное тело до этого размера дочитывается и отбрасывается перед ответом
CLOUD_TICKET_TTL = 30 * 60      # секунд: билет вопроса об облачной папке (БД-8б (а))
CLOUD_TICKETS_MAX = 64
DRAIN_TIMEOUT = 2               # секунд на всё такое дочитывание вместе (общий срок, а не на одно чтение)
CONSPECT_CLIP_TOKEN_TTL = 10 * 60   # секунд: непрозрачный токен ссылки на звук свёртки (шаг D2)
# Тот же приём — в review_page.py (там свои копии констант и _refuse): правя один, смотри и другой.


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """Сервер, который не делит порт с другим процессом.

    HTTPServer включает SO_REUSEADDR, а на Windows с ним второй экран молча занимает порт,
    который уже слушает прежний: новый адрес выдаётся, но запросы уходят старому.
    Без него и с SO_EXCLUSIVEADDRUSE занятый порт даёт OSError, и берётся следующий.
    """
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def pick_audio_path():
    """Нативное окно выбора файла Windows: диалог в отдельном процессе, экран продолжает отвечать.

    Веб-страница не может получить полный путь из <input type="file">, поэтому диалог
    открывает сам локальный сервер. Путь выбирает человек; сервер путь не угадывает.
    Окно открывает `file_dialog.py` (системный диалог через ctypes): в частном Python программы
    tkinter нет, а окно у них одно и то же.
    """
    import subprocess
    script = Path(__file__).resolve().with_name("file_dialog.py")
    try:
        out = subprocess.run([sys.executable, str(script)], capture_output=True,
                             text=True, encoding="utf-8", timeout=300, creationflags=0x08000000 if sys.platform == 'win32' else 0).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


def pick_audio_response():
    if sys.platform != "win32":
        return {"path": None, "reason": "Окно выбора недоступно. Введите полный путь к записи на сервере."}
    return {"path": pick_audio_path()}

def segment_text(segment):
    words = segment.get("words") or []
    if isinstance(segment.get("text"), str) and segment["text"]:
        return segment["text"]
    return " ".join(str(word.get("w", "")) for word in words if isinstance(word, dict))


def result_view(data):
    """Сокращённый вид SQLite-записи для экрана; полные данные остаются в БД и файлах."""
    segments = []
    for segment in data.get("segments") or []:
        if not isinstance(segment, dict):
            continue
        segments.append({"start": segment.get("start"), "end": segment.get("end"),
                         "speaker": segment.get("speaker") or segment.get("label"),
                         "text": segment_text(segment)})
    doubts = [{"id": item.get("id"), "text": item.get("text"), "t1": item.get("t1"),
               "t2": item.get("t2"), "status": item.get("status", "open")}
              for item in data.get("review") or [] if isinstance(item, dict)]
    return {"recording_id": data.get("recording_id"), "title": data.get("title"),
            "duration": data.get("duration"), "speakers": data.get("speakers"),
            "speaker_names": data.get("speaker_names"),
            "names_confirmed": data.get("names_confirmed"),
            "source_revision": data.get("source_revision"),
            "review_revision": data.get("review_revision"),
            "document_sync": data.get("document_sync"),
            "files": _shown_files({"json": data.get("json"), "markdown": data.get("markdown"),
                                   "manifest": data.get("manifest")}),
            "segments": segments, "doubts": doubts}


def _shown_files(files):
    """Пути файлов для показа в регистре с диска: база хранит корень в нижнем регистре."""
    import core_conflicts
    cache = {}
    return {kind: (str(core_conflicts._real_case(path, cache)) if isinstance(path, str) and path else path)
            for kind, path in files.items()}


def state_ru(state, request=None):
    """Состояние словами. Запрос, от запуска которого человек отказался (ASR-запуск `abandoned`), — «отменён»."""
    if state == "failed" and request and any(run.get("state") == "abandoned" for run in request.get("runs") or []):
        return "запуск отменён"
    return {"queued": "в очереди", "starting": "запуск", "running": "выполняется",
            "processed": "обработано", "waiting_model": "ожидает конспект от модели",
            "completed": "завершено", "failed": "ошибка модельного шага",
            "interrupted": "прервано"}.get(state, state)


def explain_failure(ex):
    """Текст отказа для человека — те же правила, что у ответов экрана на запросы."""
    if isinstance(ex, core.CoreError):
        return str(ex)
    if isinstance(ex, (storage.StorageError, sqlite3.Error, OSError)):
        return core.explain_error(ex)
    if isinstance(ex, (ValueError, KeyError)):
        return f"не удалось обработать запрос: {ex}"
    return core.explain_error(ex)


class BackupTasks:
    """Резерв по просьбе человека в фоне (БД-7): поток делает core.backup_store, страница спрашивает ход.

    Одновременно — один резерв: второй запрос, пока идёт первый, получает отказ. Задачи живут, пока работает экран;
    отчёт — тот же, что у прежнего синхронного api/backup."""

    def __init__(self):
        self._lock = threading.Lock()
        self._tasks = {}
        self._running = None

    def start(self, destination):
        with self._lock:
            if self._running is not None:
                raise core.CoreError("Резерв уже делается: дождитесь его окончания.")
            task_id = secrets.token_hex(8)
            task = {"task_id": task_id, "state": "running", "stage": None, "started": time.monotonic()}
            self._tasks[task_id] = task
            self._running = task_id

        def stage(name):
            with self._lock:
                task["stage"] = name

        def work():
            try:
                result = core.backup_store(destination, on_stage=stage)
                outcome = {"state": "done", "result": result}
            except BaseException as ex:          # поток не должен умереть молча: человек видит причину
                outcome = {"state": "failed", "error": explain_failure(ex)}
            with self._lock:
                task.update(outcome)
                task["seconds"] = round(time.monotonic() - task["started"], 1)
                self._running = None

        threading.Thread(target=work, name="backup-" + task_id, daemon=True).start()
        return self.status(task_id)

    def status(self, task_id):
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise core.CoreError("Такого резерва нет: возможно, экран перезапускали. Создайте резерв заново.")
            view = {key: value for key, value in task.items() if key != "started"}
            if task["state"] == "running":
                view["seconds"] = round(time.monotonic() - task["started"], 1)
            return view

    def wait(self, task_id, timeout=60):
        """Для тестов и командной строки: дождаться конца задачи."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            view = self.status(task_id)
            if view["state"] != "running":
                return view
            time.sleep(0.02)
        raise TimeoutError("backup task did not finish")


def health():
    """Полоса о состоянии базы (БД-4): строки и вопрос о пределе резервов; пусто — всё в порядке."""
    import autobackup
    import dbguard
    known = dbguard.view()
    lines = [known["message"]] if known.get("ok") is False else []
    try:
        backups = autobackup.status_view()
    except Exception:                               # полоса не должна ломать экран
        backups = {"lines": [], "question": None}
    return {"lines": lines + backups["lines"], "question": backups["question"]}


def data_dir_banner():
    """БД-8а: полоса вверху экрана, если папка данных или резервов в облаке или на сетевом диске; иначе пусто.
    Только читает признаки папки; сбой проверки — без полосы."""
    try:
        import cloudpaths
        found = cloudpaths.data_dir_warnings(paths.DATA_DIR)
    except Exception:
        return ""
    return "".join(f'<p class="warn" role="alert" data-banner="data-dir"><b>{html_lib.escape(line)}</b></p>\n'
                   for line in found)


def make_server(port):
    """Собрать локальный сервер экрана; возвращает (server, url, last)."""
    last = [time.time()]
    backups = BackupTasks()
    token = secrets.token_urlsafe(32)
    prefix = f"/{token}/"
    cloud_tickets = {}      # БД-8б (а): билет вопроса об облачной папке → запись, папка, варианты, срок
    tickets_lock = threading.Lock()

    def _ticketed(audio, question):
        """Вопрос страницы с одноразовым билетом: ответ кнопкой принимается только для этой записи и папки."""
        if question is None:
            return None
        now = time.monotonic()
        ticket = secrets.token_urlsafe(16)
        with tickets_lock:
            for key in [k for k, t in cloud_tickets.items() if t["expires"] < now]:
                cloud_tickets.pop(key, None)
            while len(cloud_tickets) >= CLOUD_TICKETS_MAX:
                cloud_tickets.pop(next(iter(cloud_tickets)))
            cloud_tickets[ticket] = {"audio": audio, "folder": question["folder"],
                                     "scopes": list(question["scopes"]), "expires": now + CLOUD_TICKET_TTL}
        return {**question, "ticket": ticket}

    def _take_ticket(ticket):
        with tickets_lock:
            return cloud_tickets.pop(str(ticket or ""), None)

    clip_tokens = {}            # шаг D2: непрозрачный токен звука свёртки → только селекторы места; путь браузер не задаёт
    clip_tokens_lock = threading.Lock()

    def _issue_clip_token(selector):
        now = time.monotonic()
        token = secrets.token_urlsafe(24)
        with clip_tokens_lock:
            for key in [k for k, t in clip_tokens.items() if t["expires"] < now]:
                clip_tokens.pop(key, None)
            clip_tokens[token] = {**selector, "expires": now + CONSPECT_CLIP_TOKEN_TTL}
        return token

    def _clip_token(token):
        with clip_tokens_lock:
            entry = clip_tokens.get(str(token or ""))
            if entry is not None and entry["expires"] < time.monotonic():
                clip_tokens.pop(str(token), None)
                return None
            return dict(entry) if entry is not None else None

    def _conspect_audio_selector(body):
        """Селекторы из тела запроса; лишнее поле (путь, токен, время) — отказ до чтения базы."""
        if set(body) - {"conspect_id", "conspect_revision", "section_index", "quote_id"}:
            raise ValueError("запрос звука свёртки принимает только селекторы места, без путей")
        conspect_id = body.get("conspect_id")
        if not isinstance(conspect_id, str) or not conspect_id:
            raise ValueError("нужен conspect_id свёртки")
        if type(body.get("conspect_revision")) is not int:
            raise ValueError("нужна целая conspect_revision")
        section_index, quote_id = body.get("section_index"), body.get("quote_id")
        if (section_index is None) == (quote_id is None):
            raise ValueError("нужен ровно один селектор: section_index или quote_id")
        return {"conspect_id": conspect_id, "conspect_revision": body["conspect_revision"],
                "section_index": section_index, "quote_id": quote_id}

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # URL содержит секрет сессии: не записывать запрос целиком в журнал.
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8", headers=(), close=False):
            b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b)

        def _length(self):
            """Объявленная длина тела POST или None, если заголовок неверен или тело идёт частями."""
            length = self.headers.get("Content-Length", "")
            if len(length) > 12 or not length.isascii() or not length.isdecimal() or self.headers.get("Transfer-Encoding"):
                return None
            return int(length)

        def _refuse(self, code, body):
            """Ранний отказ на POST, пока тело ещё не прочитано. Закрытие соединения с непрочитанным телом в Windows
            даёт клиенту сброс (WinError 10053) вместо ответа: браузер видит обрыв, а не отказ. Поэтому объявленное
            тело до MAX_DRAIN_BYTES дочитывается и отбрасывается, всё вместе не дольше DRAIN_TIMEOUT от начала (общий
            срок: перед каждым куском сокету ставится остаток), потом идёт ответ; больше, без длины или не пришедшее
            в срок — отвечаем сразу, соединение закрывается. Тот же приём — в review_page.py."""
            n = self._length()
            if n and n <= MAX_DRAIN_BYTES:
                deadline = time.monotonic() + DRAIN_TIMEOUT
                left = n
                try:
                    while left > 0:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self.connection.settimeout(remaining)
                        chunk = self.rfile.read1(min(65536, left))
                        if not chunk:
                            break
                        left -= len(chunk)
                except OSError:
                    pass
                self.connection.settimeout(DRAIN_TIMEOUT)     # запись ответа — со своим запасом, не с остатком срока
            self._send(code, body, close=True)

        def _path(self, post=False):
            refuse = self._refuse if post else self._send
            host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != host:
                refuse(403, {"error": "недопустимый адрес"})
                return None
            if post and self.headers.get("Origin") != f"http://{host}":
                refuse(403, {"error": "недопустимый источник"})
                return None
            u = urlparse(self.path)
            if not u.path.startswith(prefix):
                refuse(403, {"error": "недействительная сессия"})
                return None
            return u.path[len(prefix):]

        def do_GET(self):
            u = self._path()
            if u is None:
                return
            last[0] = time.time()
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            try:
                if u in ("", "index.html"):
                    html = (HERE / "workflow.html").read_text(encoding="utf-8")
                    html = html.replace("</style>\n", "</style>\n" + data_dir_banner(), 1)
                    return self._send(200, SKELETON.replace("{BODY}", html).encode("utf-8"),
                                      "text/html; charset=utf-8")
                if u == "api/pick":
                    return self._send(200, pick_audio_response())
                if u == "api/health":
                    return self._send(200, health())
                if u == "api/autobackup/mirror":     # папка копии на другом диске (В-2): только свой экран
                    import automirror
                    return self._send(200, automirror.screen_view())
                if u == "api/backup/status":
                    return self._send(200, backups.status(q.get("task_id", "")))
                if u == "api/requests":
                    return self._send(200, {"requests": core.workflow_list(30)})
                if u == "api/status":
                    status = core.workflow_status(q.get("request_id", ""))
                    request = status["request"]
                    return self._send(200, {
                        "request_id": q.get("request_id"), "state": request["state"],
                        "state_ru": state_ru(request["state"], request),
                        "launch_note": request.get("launch_note"),
                        "source": request["source"], "recording_id": request["recording_id"],
                        "policy_revision": request["policy_revision"],
                        "policy": request["policy"], "model_task": request["model_task"],
                        "model_failure": request["model_failure"],
                        "readiness": status["readiness"]})
                if u == "api/questions":
                    return self._send(200, core.workflow_questions(q.get("request_id", "")))
                if u == "api/result":
                    status = core.workflow_status(q.get("request_id", ""))
                    recording_id = status["request"]["recording_id"]
                    if not recording_id:
                        return self._send(200, {"recording_id": None})
                    return self._send(200, result_view(core.read_recording_result(recording_id)))
                if u == "api/recordings":
                    return self._send(200, core_screen.recording_list())
                if u == "api/recording":
                    # запись без запроса: тот же вид результата, что у api/result, и сводка записи рядом
                    view = core_screen.recording_view(q.get("recording_id", ""))
                    return self._send(200, {"recording": view["recording"], "requests": view["requests"],
                                            "result": result_view(view["data"])})
                if u == "api/conspects":
                    recording_id = q.get("recording_id", "")
                    return self._send(200, {"conspects": core.recording_conspects(recording_id)})
                if u == "api/conspect-audio/clip":
                    # D2: токен ведёт только к селекторам в памяти сервера; клип строится свежим
                    # resolve в каталоге одного запроса и убирается после ответа (clip_request).
                    import conspect_audio
                    import recordings
                    entry = _clip_token(q.get("token", ""))
                    if entry is None:
                        return self._send(404, {"error": "ссылка на звук неверна или истекла: нажмите «Прослушать» ещё раз"})
                    if not q.get("part", "").isdecimal():
                        return self._send(400, {"error": "неверный номер части звука"})
                    part = int(q["part"])
                    try:
                        with contextlib.closing(recordings.open_store(readonly=True)) as store, \
                                conspect_audio.clip_request(
                                    store, entry["conspect_id"], entry["conspect_revision"],
                                    section_index=entry["section_index"],
                                    quote_id=entry["quote_id"]) as built:
                            if part >= len(built["clips"]):
                                return self._send(404, {"error": "такой части звука нет"})
                            data = Path(built["clips"][part]["path"]).read_bytes()
                    except conspect_audio.ResolveError as ex:
                        return self._send(400, {"error": ex.message, "code": ex.code})
                    return self._send(200, data, "audio/mpeg")
                if u == "api/history":
                    kind = q.get("kind", "transcript")
                    return self._send(200, {"revisions": core.recording_revisions(
                        q.get("recording_id", ""), kind)})
                if u == "api/revision":
                    return self._send(200, core.read_recording_revision(
                        q.get("recording_id", ""), q.get("kind", "transcript"),
                        int(q.get("revision", "0"))))
                if u == "api/leftovers":
                    # остатки после обрывов (БД-9а): только список, ничего не удаляется и не открывается
                    return self._send(200, core.leftovers_report())
                if u == "api/conflicts/all":
                    return self._send(200, core.list_all_conflicts())
                if u == "api/conflicts":
                    recording_id = q.get("recording_id", "")
                    return self._send(200, {
                        "documents": core.list_document_conflicts(recording_id),
                        "conspects": core.list_conspect_conflicts(recording_id)})
                return self._send(404, {"error": "не найдено"})
            except core.CoreError as ex:
                return self._send(400, {"error": str(ex)})
            except (storage.StorageError, sqlite3.Error, OSError) as ex:
                return self._send(400, {"error": core.explain_error(ex)})
            except (ValueError, KeyError) as ex:
                return self._send(400, {"error": f"не удалось выполнить запрос: {ex}"})
            except Exception as ex:    # неизвестный сбой: человек видит русское пояснение и причину, а не оборванную связь
                return self._send(500, {"error": core.explain_error(ex)})

        def do_POST(self):
            u = self._path(post=True)
            if u is None:
                return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return self._refuse(415, {"error": "недопустимый тип данных"})
            n = self._length()
            if n is None:
                return self._refuse(400, {"error": "неверная длина запроса"})
            if n <= 0 or n > MAX_BODY_BYTES:
                return self._refuse(413, {"error": "недопустимый размер запроса"})
            self.connection.settimeout(30)
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("ожидается объект запроса")
                last[0] = time.time()
                if u == "api/start/check":
                    # БД-8б (а): только чтение — нужен ли ответ человека о документах в облачной папке
                    audio = str(body.get("audio", "")).strip()
                    if not audio or len(audio) > 300:
                        return self._send(400, {"error": "укажите путь к записи"})
                    return self._send(200, {"cloud_question": _ticketed(audio, core.cloud_question(audio))})
                if u == "api/start":
                    audio = str(body.get("audio", "")).strip()
                    if not audio or len(audio) > 300:
                        return self._send(400, {"error": "укажите путь к записи"})
                    # ответ человека кнопкой экрана; проверка здесь, а не только на странице: без ответа запуска нет.
                    # Ответ принимается только с билетом вопроса, показанного страницей для этой же записи
                    # (T276-1, T276-2): билет одноразовый и несёт папку, о которой спрошено.
                    answer = body.get("cloud_answer")
                    if answer is not None and answer not in ("folder", "client"):
                        raise ValueError("cloud_answer: folder или client")
                    cloud_answer = None
                    if answer:
                        ticket = _take_ticket(body.get("cloud_ticket"))
                        if ticket is None or ticket["expires"] < time.monotonic() or ticket["audio"] != audio \
                                or answer not in ticket["scopes"]:
                            return self._send(400, {"error": "Ответ не относится к показанному вопросу об этой "
                                                             "записи: обработка не запущена, ответ не записан. "
                                                             "Нажмите «Запустить обработку» ещё раз."})
                        cloud_answer = {"scope": answer, "how": "screen", "folder": ticket["folder"]}
                    for key in ("require_conspect", "allow_cloud_model"):
                        if type(body.get(key)) is not bool:
                            raise ValueError(f"{key}: требуется логическое значение")
                    for key in ("require_named_speakers", "require_human_verification"):
                        if key in body and type(body[key]) is not bool:
                            raise ValueError(f"{key}: требуется логическое значение")
                    import product_policy
                    policy = product_policy.resolve({
                        key: body[key] for key in (
                            "require_conspect", "allow_cloud_model", "require_named_speakers",
                            "require_human_verification", "participation",
                            "goal", "question_budget", "speaker_hints") if key in body
                    })
                    try:
                        return self._send(200, core.start_workflow(audio, policy, cloud_answer=cloud_answer))
                    except core.CloudQuestion as ex:
                        question = {key: ex.question.get(key) for key in (
                            "text", "client", "scopes", "folder", "folder_path")}
                        if ex.question.get("closed_request_id"):     # T274f-3: закрытый до запуска запрос — видно
                            question.update(closed_request_id=ex.question["closed_request_id"],
                                            closed_state=ex.question.get("closed_state") or "unknown")
                        return self._send(409, {"error": str(ex), "cloud_question": _ticketed(audio, question)})
                if u in ("api/backup", "api/backup/check"):
                    destination = str(body.get("destination", "")).strip()
                    if not destination or len(destination) > 300:
                        return self._send(400, {"error": "укажите путь к новому файлу резерва"})
                    # БД-8а, T268-1, T272-2: предупреждение об облаке или сети — до создания копии, и проверка здесь,
                    # а не только на странице: без признака согласия резерв в облако не создаётся
                    check = core.backup_destination_check(destination)
                    if u == "api/backup/check":
                        return self._send(200, check)
                    if check["warning"] and body.get("accept_warning") is not True:
                        return self._send(409, {"error": "резерв не создан: место требует подтверждения человека",
                                                **check})
                    return self._send(200, core.backup_store(destination))
                if u == "api/autobackup/answer":     # ответ человека на вопрос о пределе резервов (БД-4(б))
                    import autobackup
                    limit = body.get("limit_gb")
                    return self._send(200, autobackup.answer(str(body.get("choice", "")), limit))
                if u == "api/autobackup/mirror":     # человек указывает или выключает папку на другом диске (В-2)
                    import automirror
                    folder = str(body.get("dir", "")).strip()
                    if len(folder) > 300:
                        return self._send(400, {"error": "слишком длинный путь"})
                    return self._send(200, automirror.set_dir(folder))
                if u == "api/backup/start":          # то же в фоне с ходом (БД-7): страница спрашивает api/backup/status
                    destination = str(body.get("destination", "")).strip()
                    if not destination or len(destination) > 300:
                        return self._send(400, {"error": "укажите путь к новому файлу резерва"})
                    check = core.backup_destination_check(destination)    # то же согласие, что у api/backup
                    if check["warning"] and body.get("accept_warning") is not True:
                        return self._send(409, {"error": "резерв не создан: место требует подтверждения человека",
                                                **check})
                    return self._send(200, backups.start(destination))
                if u == "api/abandon/prepare":
                    return self._send(200, core.workflow_abandon_snapshot(str(body.get("request_id", ""))))
                if u == "api/abandon/confirm":
                    return self._send(200, core.workflow_abandon(body.get("snapshot")))
                if u == "api/launch/again":
                    return self._send(200, core.workflow_launch_again(str(body.get("request_id", "")),
                                                                      body.get("allow_cloud_model")))
                if u == "api/verify/prepare":
                    return self._send(200, core.workflow_verification_snapshot(
                        str(body.get("request_id", ""))))
                if u == "api/verify/confirm":
                    return self._send(200, core.workflow_confirm_verification(body.get("snapshot")))
                if u == "api/quotes/repair/prepare":
                    return self._send(200, core.workflow_repair_quotes_prepare(str(body.get("request_id", ""))))
                if u == "api/quotes/repair/confirm":
                    # Облако вызывается только по явному согласию из окна и по снимку того, что человек видел.
                    if body.get("allow_cloud_model") is not True:
                        return self._send(400, {"error": "Нужно явное согласие на отправку: ничего не отправлено."})
                    snapshot = body.get("snapshot")
                    if not isinstance(snapshot, dict):
                        return self._send(400, {"error": "Нет снимка того, что уйдёт в облако: откройте окно заново."})
                    return self._send(200, core.workflow_repair_quotes(
                        str(snapshot.get("request_id", "")), via="screen", snapshot=snapshot, allow_cloud_model=True))
                if u == "api/conspect-audio/prepare":
                    # D2: свежий resolve по явной ревизии свёртки; ответ — непрозрачный токен и
                    # метаданные частей без пути к аудио. Токен хранит только селекторы.
                    import conspect_audio
                    import recordings
                    selector = _conspect_audio_selector(body)
                    try:
                        with contextlib.closing(recordings.open_store(readonly=True)) as store:
                            resolved = conspect_audio.resolve(
                                store, selector["conspect_id"], selector["conspect_revision"],
                                section_index=selector["section_index"],
                                quote_id=selector["quote_id"])
                    except conspect_audio.ResolveError as ex:
                        return self._send(400, {"error": ex.message, "code": ex.code,
                                                "completeness": "incomplete",
                                                "missing_word_ids": ex.missing_word_ids,
                                                "duplicate_word_ids": ex.duplicate_word_ids,
                                                "invalid_word_ids": ex.invalid_word_ids})
                    return self._send(200, {
                        "token": _issue_clip_token(selector),
                        "completeness": resolved["completeness"],
                        "source_revision": resolved["source_revision"],
                        "conspect_revision": resolved["conspect_revision"],
                        "conspect_id": resolved["conspect_id"],
                        "text": resolved["text"], "warnings": resolved["warnings"],
                        "parts": [{"index": part["index"], "kind": part["kind"],
                                   "also_index": part["also_index"], "text": part["text"],
                                   "word_ids": part["word_ids"], "t1": part["t1"], "t2": part["t2"],
                                   "clip_t1": part["clip_t1"], "clip_t2": part["clip_t2"]}
                                  for part in resolved["parts"]]})
                if u == "api/restore/prepare":
                    return self._send(200, core.prepare_restore_snapshot(
                        str(body.get("recording_id", "")), int(body.get("source_revision", 0)),
                        int(body.get("review_revision", 0))))
                if u == "api/restore/confirm":
                    return self._send(200, core.restore_recording_revision(body.get("snapshot")))
                conflict = (str(body.get("recording_id", "")), str(body.get("conflict_id", "")),
                            str(body.get("kind") or "document"))    # kind — область: document или conspect
                if u == "api/conflict/preview":
                    return self._send(200, core.preview_conflict(*conflict))
                if u == "api/conflict/copy":
                    copy = core.conflict_copy(*conflict)
                    return self._send(200, copy["data"], "application/octet-stream", [
                        ("Content-Disposition", "attachment; filename*=UTF-8''" + quote(copy["name"], safe=""))])
                if u == "api/conflict/resolve":
                    if body.get("confirm") is not True:
                        return self._send(400, {"error": "Нужно явное подтверждение замены файла."})
                    return self._send(200, core.replace_conflict_file(body.get("snapshot")))
                if u == "api/conflict/retry":
                    return self._send(200, core.retry_conflict_file(*conflict))
                return self._send(404, {"error": "не найдено"})
            except core.CoreError as ex:
                return self._send(400, {"error": str(ex)})
            except (storage.StorageError, sqlite3.Error, OSError) as ex:
                return self._send(400, {"error": core.explain_error(ex)})
            except (ValueError, KeyError) as ex:
                return self._send(400, {"error": f"не удалось обработать запрос: {ex}"})
            except llm_provider.ProviderError as ex:     # отказ облачного исполнителя: человек видит его причину
                return self._send(400, {"error": str(ex), "error_code": ex.code})
            except Exception as ex:    # неизвестный сбой: человек видит русское пояснение и причину, а не оборванную связь
                return self._send(500, {"error": core.explain_error(ex)})

    srv, port = None, port
    for port in range(port, port + 20):
        try:
            srv = ExclusiveHTTPServer(("127.0.0.1", port), H)
            break
        except OSError:
            continue
    if srv is None:
        raise SystemExit("нет свободного порта")
    return srv, f"http://127.0.0.1:{port}{prefix}", last


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--hours", type=float, default=6.0)
    a = ap.parse_args(argv)
    import autobackup
    import dbguard
    checked = dbguard.ensure_checked()              # БД-4(а): провал увидит полоса экрана и журнал
    if checked is not None and checked["ok"] is False:
        print("[экран] база записей не прошла проверку целостности: запись в неё остановлена", file=sys.stderr,
              flush=True)
    autobackup.start_at_launch("экран")             # БД-4(б): снимок до первой записи экрана
    srv, url, last = make_server(a.port)
    print(f"[экран] {url}", file=sys.stderr, flush=True)

    def idle():
        while time.time() - last[0] < a.hours * 3600:
            time.sleep(30)
        srv.shutdown()

    threading.Thread(target=idle, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
