"""Ядро rus-transcriber: задачи (запуск, статус, отмена), чтение стенограмм, настройки, данные.

Здесь нет ничего, что знало бы про MCP, Claude или любой другой клиент. Слои управления — server.py (MCP) и
rt.py (командная строка) — только вызывают эти функции и показывают результат. Любой третий слой (HTTP, окно,
другой протокол) строится так же.

Соглашения: функции возвращают обычные структуры (dict, list, str); понятная пользователю ошибка — CoreError.
Опасные действия (выгрузка, загрузка, удаление, очистка, перенос) здесь только исполняются; решение человека
получает слой управления (confirm.py для MCP, ввод в терминале для rt.py).
"""
import bisect
import collections
import difflib
import json
import hashlib
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import paths  # noqa: E402  (дочерние процессы унаследуют HF_HOME и др.)
import settings  # noqa: E402
import data_io  # noqa: E402
import core_apply  # noqa: E402
from core_apply import CoreError  # noqa: E402,F401

JOBS = paths.JOBS
JOBS.mkdir(parents=True, exist_ok=True)

ACTIVE = ("queued", "running")
FINISHED = ("done", "error", "cancelled")


class CloudQuestion(CoreError):
    """БД-8б (а): запуск не начат — запись в облачной папке, нужен ответ человека. question — что спросить
    (text, client, scopes, folder, folder_path); слой управления получает ответ человека и повторяет запуск с
    cloud_answer, где folder — ключ папки из вопроса."""

    def __init__(self, question):
        super().__init__(question["text"])
        self.question = question


def _cloud_require(store, audio_path, cloud_answer):
    """Проверка облачной папки перед запуском: (предупреждения, разрешено без записанного ответа)."""
    import cloud_decisions
    import storage
    try:
        return cloud_decisions.require(store, audio_path, cloud_answer)
    except cloud_decisions.CloudQuestion as ex:
        raise CloudQuestion(ex.question) from None
    except cloud_decisions.CloudRefusal as ex:
        raise CoreError(str(ex)) from None
    except (OSError, storage.StorageError) as ex:
        raise CoreError("Ответ о документах в облачной папке не записан: обработка не запущена.") from ex


def cloud_question(audio_path):
    """Только чтение: вопрос о документах в облачной папке для записи audio_path или None (экран, MCP)."""
    import cloud_decisions
    import recordings
    store = recordings.open_store()
    try:
        state = cloud_decisions.check(store, audio_path)
    except cloud_decisions.CloudRefusal as ex:
        raise CoreError(str(ex)) from None
    finally:
        store.close()
    if state["state"] != "ask":
        return None
    return {key: state[key] for key in ("text", "client", "scopes", "folder", "folder_path")}


# ---------- процессы и статусы задач ----------
def _posix_alive(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        state = stat[stat.rindex(")") + 2:].split()[0]
    except (OSError, ValueError, IndexError):
        return True
    return state != "Z"

def alive(pid):
    """Жив ли процесс (без psutil; os.kill на Windows процесс бы завершил)."""
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))       # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259           # STILL_ACTIVE
    return _posix_alive(pid)


def process_start_time(pid):
    """Метка запуска процесса (не зависит от часов), чтобы отличить его от процесса с тем же PID позже.

    Windows: время создания из GetProcessTimes; Linux: starttime из /proc. None — узнать нельзя.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not k.GetProcessTimes(h, ctypes.byref(created), ctypes.byref(exited),
                                     ctypes.byref(kernel), ctypes.byref(user)):
                return None
            return (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            k.CloseHandle(h)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        return int(stat[stat.rindex(")") + 2:].split()[19])   # поле 22: starttime
    except (OSError, ValueError, IndexError):
        return None


def _pid_record(job_id):
    """(pid, метка запуска или None) из PID-файла задачи; None, если файла нет."""
    if not _valid_job_id(job_id):
        return None
    try:
        parts = _job_path(job_id, ".pid").read_text(encoding="utf-8").split()
        pid = int(parts[0])
        start = int(parts[1]) if len(parts) > 1 else None
    except (OSError, ValueError, IndexError):
        return None
    return pid, start


def pid_of(job_id):
    rec = _pid_record(job_id)
    return rec[0] if rec else None


def job_process_alive(job_id):
    """True — процесс задачи жив и это именно он; False — его нет (или PID занят другим процессом);
    None — процесс с этим PID жив, но принадлежность задаче подтвердить нельзя (старый PID-файл)."""
    rec = _pid_record(job_id)
    if not rec:
        return False
    pid, start = rec
    if not alive(pid):
        return False
    if start is None:
        return None
    current = process_start_time(pid)
    if current is None:
        return None
    return current == start


def _valid_job_id(job_id):
    return isinstance(job_id, str) and bool(
        re.fullmatch(r"(?:\d{8}-\d{6}-[a-z][0-9a-f]{5}|workflow-[0-9a-f]{32})", job_id))


def _job_path(job_id, suffix):
    if not _valid_job_id(job_id):
        raise CoreError("Недопустимый идентификатор задачи")
    root = JOBS.resolve()
    path = (JOBS / f"{job_id}{suffix}").resolve()
    if not path.is_relative_to(root):
        raise CoreError("Путь задачи находится вне каталога jobs")
    return path


def _linux_queue_marker(job_id):
    if sys.platform != "linux" or not _valid_job_id(job_id):
        return False
    marker = JOBS / f"{job_id}.00000000.event"
    if marker.is_symlink():
        raise CoreError("Файл очереди является ссылкой; состояние задачи не проверено")
    return marker.exists()


def _linux_queue_status(job_id):
    import linux_queue_control as queue
    try:
        state = queue.status(paths.DATA_DIR, JOBS, job_id)
        if state is None:
            raise ValueError("запись очереди отсутствует")
        result = queue.read_status(paths.DATA_DIR, JOBS, job_id)
        current = state['state']
        if current in ('queued', 'starting', 'running', 'cancelling'):
            try:
                queue.ensure_dispatcher(paths.DATA_DIR, JOBS)
            except (OSError, ValueError, RuntimeError) as exc:
                result['queue_warning'] = f"Диспетчер очереди недоступен: {exc}"
        if current in ('queued', 'starting'):
            result.update(state='queued', stage='в очереди')
        elif current == 'cancelling':
            result.update(state='running', stage='отмена процесса')
        elif current == 'interrupted':
            result.update(state='error', stage='запуск прерван', error='Задача не была запущена; начните её снова.')
        elif current in ('cancelled', 'error'):
            result.update(state=current, stage='отменено' if current == 'cancelled' else 'ошибка очереди')
        elif current == 'running' and result.get('state') in ('error', 'cancelled'):
            result.update(state='running', stage='проверка завершения процесса')
        return result
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise CoreError(f"Не удалось проверить очередь задачи: {exc}") from exc


def job_status(job_id):
    """Статус задачи (dict) или None, если такой задачи нет. Если процесс пропал без итога — state=error.

    Готовая расшифровка старого формата при работе с базой ведёт к перенесённой записи (М-2, `_legacy_redirect`).
    """
    s = _linux_queue_status(job_id) if _linux_queue_marker(job_id) else _read_job_status(job_id)
    if s and s.get("state") == "done" and s.get("json") and "report" not in s:
        return _legacy_redirect(job_id, s)
    return s


def _legacy_redirect(job_id, s):
    """Старая задача после переключения на базу: статус перенесённой записи вместо старого файла.

    Только чтение: база открывается на чтение, файл задачи и старые файлы не меняются. Если единственной
    перенесённой копии с тем же содержимым нет, статус прежний с `migration_hint`; отказ с той же подсказкой
    даст `recordings.open_for_document`.
    """
    if not Path(paths.STATE_DB).is_file():
        return s
    import recordings
    import storage
    try:
        store = recordings.open_store(readonly=True)
    except (storage.StorageError, sqlite3.Error):
        return s
    try:
        if recordings.resolve_document(store, s["json"]) is not None:
            return s          # задача сделана уже в базе
        store.current_identity()
        found = recordings.find_migrated(store, s["json"])
        if found["state"] != "found":
            if recordings.document_backend_hint(s["json"]) == "sqlite":
                return s      # выгрузка записи базы, не старый файл: подсказка о переносе не к месту
            return {**s, "migration_hint": found["hint"]}
        rid = found["recording_id"]
        data = recordings.load_recording(store, rid)
        out = {**s, "json": data["json"], "markdown": data["markdown"], "recording_id": rid,
               "recording_ref": "recording:" + rid, "document_sync": data["document_sync"],
               "legacy_json": s["json"], "legacy_markdown": s.get("markdown"), "redirected_from": job_id,
               "migration_hint": found["hint"]}
        variant = recordings.migration_info(store, rid).get("variant") or {}
        if variant and not variant.get("main"):
            out["variant_main"] = False
            out["main_recording_id"] = recordings.main_variant_of(store, rid)
        return out
    except (OSError, ValueError, KeyError, sqlite3.Error, storage.StorageError):
        return s              # прежний путь: отказ и подсказку даст open_for_document
    finally:
        store.close()


def _read_job_status(job_id):
    """Статус из файла задачи как есть, без перехода к записи в базе."""
    if not _valid_job_id(job_id):
        return None
    p = _job_path(job_id, ".json")
    if not p.exists():
        return None
    for _ in range(3):        # файл могут как раз заменять (os.replace в worker) — пробуем ещё раз
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            break
        except (json.JSONDecodeError, OSError):
            time.sleep(0.1)
    else:
        return {"state": "running", "stage": "обновляется"}
    if d.get("state") in ACTIVE:
        if pid_of(job_id) and job_process_alive(job_id) is False:
            time.sleep(0.5)          # процесс мог только что записать итог
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
            if d.get("state") in ACTIVE:
                d.update(state="error", stage="процесс завершился без итога",
                         error=f"процесс задачи пропал — подробности в jobs\\{job_id}.log")
    return d


def _need(job_id):
    s = job_status(job_id)
    if not s:
        raise CoreError(f"Задача {job_id} не найдена")
    return s


def launch(script, args, src, kind, *, initial_state=None, job_id=None):
    """Запускает фоновый процесс-задачу (worker.py и др.), возвращает job_id."""
    job_id = job_id or time.strftime("%Y%m%d-%H%M%S-") + kind[0] + uuid.uuid4().hex[:5]
    if sys.platform == "linux" and script in ("worker.py", "bench.py"):
        if not _valid_job_id(job_id):
            raise CoreError("Недопустимый идентификатор задачи")
        import linux_queue_control as queue
        try:
            queue.enqueue(paths.DATA_DIR, JOBS, job_id, script, src, args, kind, initial_state)
            try:
                queue.ensure_dispatcher(paths.DATA_DIR, JOBS)
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"Задача {job_id} в очереди; диспетчер пока недоступен: {exc}", file=sys.stderr, flush=True)
            return job_id
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            raise CoreError(f"Не удалось поставить задачу {job_id} в очередь: {exc}") from exc
    status = _job_path(job_id, ".json")
    with status.open("x", encoding="utf-8") as stream:
        json.dump({**(initial_state or {}), "state": "queued", "kind": kind, "file": str(src)},
                  stream, ensure_ascii=False)
    log = None
    try:
        cmd = [sys.executable, str(HERE / script), str(src), "--status", str(status), *args]
        log = open(JOBS / f"{job_id}.log", "w", encoding="utf-8")
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                cwd=str(HERE), creationflags=flags, env=env)
    except BaseException:
        if log is not None:
            try:
                log.close()
            except OSError:
                pass
        try:
            status.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    import jobslots
    pid_path = _job_path(job_id, ".pid")
    try:
        with jobslots.file_lock(_job_path(job_id, ".status.lock")):
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=JOBS,
                                             prefix=job_id + ".", suffix=".pid.tmp", delete=False) as f:
                start = process_start_time(proc.pid)
                f.write(str(proc.pid) if start is None else f"{proc.pid} {start}")
                tmp = Path(f.name)
            try:
                os.replace(tmp, pid_path)
            finally:
                tmp.unlink(missing_ok=True)
            current = job_status(job_id) or {}
            if current.get("state") in FINISHED:
                pid_path.unlink(missing_ok=True)
    except OSError as ex:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        pid_path.unlink(missing_ok=True)
        raise CoreError(f"Не удалось сохранить PID задачи; worker мог остаться запущенным: {ex}") from ex
    return job_id


def cancel_job(job_id):
    """Останавливает идущую или ждущую задачу вместе с дочерними процессами; готовые результаты не трогает."""
    if _linux_queue_marker(job_id):
        import linux_queue_control as queue
        try:
            result = queue.cancel(paths.DATA_DIR, JOBS, job_id)
            if result is None:
                raise ValueError("запись очереди отсутствует")
            if result['state'] == 'cancelling':
                queue.ensure_dispatcher(paths.DATA_DIR, JOBS)
            elif result['state'] == 'interrupted':
                result = {**result, 'state': 'error', 'note': 'Запуск задачи был прерван.'}
            return {'job_id': job_id, **result}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            raise CoreError(f"Не удалось безопасно отменить задачу: {exc}") from exc
    s = _need(job_id)
    if s.get("state") in FINISHED:
        return {"job_id": job_id, "state": s.get("state"), "note": "задача уже не идёт"}
    pid = pid_of(job_id)
    killed = False
    owned = job_process_alive(job_id) if pid else False
    if owned is None:
        raise CoreError("Не удалось подтвердить, что процесс с PID из файла задачи — это её worker; "
                        "процесс не завершён, статус задачи не изменён")
    if owned is False:
        pid = None          # процесса задачи нет; PID мог достаться другой программе — её не трогаем
    if pid:
        if os.name == "nt":
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True,
                               creationflags=0x08000000)
            killed = r.returncode == 0
        else:
            import signal
            os.kill(pid, signal.SIGTERM)
            killed = True
    for _ in range(10):
        if not pid or not alive(pid):
            break
        time.sleep(0.3)
    if pid and alive(pid):
        raise CoreError("Процесс не остановлен; статус задачи не изменён")
    import jobslots
    status_path = _job_path(job_id, ".json")
    with jobslots.file_lock(_job_path(job_id, ".status.lock")):
        current = job_status(job_id) or s
        if current.get("state") in FINISHED:
            return {"job_id": job_id, "state": current["state"], "note": "задача завершилась во время отмены"}
        st = {**current, "state": "cancelled", "stage": "отменено",
              "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=JOBS, delete=False) as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
            tmp = Path(f.name)
        try:
            os.replace(tmp, status_path)
        finally:
            tmp.unlink(missing_ok=True)
    return {"job_id": job_id, "state": "cancelled", "was": s.get("stage"), "process_killed": killed}


def start_transcription(audio_path, num_speakers=0, emotions=True, vocab_path="", tag="", voices=True,
                        names="", whisper="", whisper_max_repeat=-1, group="", *,
                        workflow_job_id=None, workflow_context=None, workflow_request_id=None,
                        min_speakers=0, max_speakers=0, stray_voices=False, enroll=True, screen_hints=False,
                        cloud_answer=None):
    """cloud_answer — ответ человека о документах в облачной папке ({"scope", "how"}), полученный слоем
    управления; без него для облачной папки — CloudQuestion, ничего не запущено (БД-8б (а))."""
    src = Path(audio_path).expanduser()
    if not src.exists():
        raise CoreError(f"Файл не найден: {src}")
    args = (["--speakers", str(num_speakers)] if num_speakers else []) + ([] if emotions else ["--no-emotions"])
    if min_speakers:
        args += ["--min-speakers", str(int(min_speakers))]
    if max_speakers:
        args += ["--max-speakers", str(int(max_speakers))]
    if stray_voices:
        args.append("--stray-voices")
    if not enroll:
        args.append("--no-enroll")
    if screen_hints:
        args.append("--screen-hints")
    if vocab_path:
        args += ["--vocab", vocab_path]
    if group:
        args += ["--group", group]
    if tag:
        args += ["--tag", tag]
    if not voices:
        args.append("--no-voices")
    if whisper:
        if whisper not in ("all", "doubt", "off"):
            raise CoreError('whisper: "all", "doubt" или "off"')
        args += ["--whisper", whisper]
    if whisper_max_repeat >= 0:
        args += ["--whisper-max-repeat", str(int(whisper_max_repeat))]
    names_list = [n.strip() for n in names.replace(";", ",").split(",") if n.strip()]
    if names_list:
        args += ["--names", ",".join(names_list)]
    # новые записи хранятся только в базе (Л-4а): проверка — после аргументов и до запуска тяжёлой задачи
    import recordings
    hint = f"Проверьте базу командой `rt.py db-init`; {recordings.LEGACY_FILES_HINT}."
    import storage
    if not recordings.SQLITE_RUNTIME_READY:
        raise CoreError("SQLite backend ещё не доступен: не все операции записи переведены")
    try:
        store = recordings.open_store()
        try:
            store.current_identity()
            initial_state = {"recording_context": workflow_context or recordings.operation_context(store, "model")}
            if workflow_request_id is not None:
                initial_state["workflow_request_id"] = workflow_request_id
            cloud_warnings, cloud_allowed = _cloud_require(store, src, cloud_answer)
            if cloud_allowed:
                initial_state["cloud_allowed"] = cloud_allowed      # ключ папки: worker сверяет со своей
        finally:
            store.close()
    except (OSError, storage.StorageError) as ex:
        raise CoreError("База записей не создана или недоступна. " + hint) from ex
    if workflow_job_id is None:
        job_id = launch("worker.py", args, src, "transcribe", initial_state=initial_state)
    else:
        job_id = launch("worker.py", args, src, "transcribe", initial_state=initial_state,
                        job_id=workflow_job_id)
    result = {"job_id": job_id, "file": str(src)}
    if cloud_warnings:
        result["warnings"] = cloud_warnings
    return result


def start_benchmark(audio_path, seconds=180, only="", chunk_max=20.0, min_similarity=None):
    src = Path(audio_path).expanduser()
    if not src.exists():
        raise CoreError(f"Файл не найден: {src}")
    args = ["--seconds", str(seconds), "--chunk-max", str(chunk_max)] + (["--only", only] if only else [])
    if min_similarity is not None and float(min_similarity) > 0:
        args += ["--min-similarity", str(min_similarity)]
    return {"job_id": launch("bench.py", args, src, "benchmark")}


def _hint_launch_args(hints):
    """Аргументы запуска из подсказок формы «кто на записи»; без подсказок — прежний запуск."""
    if not hints:
        return {}
    import product_policy
    num, low, high = product_policy.diarization_bounds(hints)
    return {"num_speakers": num, "min_speakers": low, "max_speakers": high,
            "names": ", ".join(p["name"] for p in hints["participants"]), "group": hints["group"],
            "stray_voices": hints["stray_voices"], "enroll": hints["enroll_profile"], "screen_hints": True}


class WorkflowNotStarted(CoreError):
    """Запрос процесса сохранён (`request_id`), но worker не запускался: сбой сразу после создания."""

    def __init__(self, request_id, error, marked, state=None):
        self.request_id = request_id
        self.marked = marked
        if marked:
            tail = " На экране он показан как «запуск не подтвердился»: его можно запустить снова или отменить."
        elif state:        # T274d-2: говорим то состояние, что есть в базе (например, его уже отменили)
            tail = f" Его состояние сейчас — «{state}»; обновите экран."
        else:
            tail = " Его состояние прочитать не удалось; обновите экран."
        super().__init__(f"Запрос {request_id} сохранён, но обработка не запускалась "
                         f"({type(error).__name__}: {str(error)[:200]}).{tail}")


def start_workflow(audio_path, policy=None, cloud_answer=None):
    """Создать сохранённый запрос и один раз запустить SQLite-worker. cloud_answer — как у start_transcription:
    облачная папка без ответа — CloudQuestion до создания запроса (БД-8б (а)).

    Без подсказок «кто на записи» (policy["speaker_hints"]) — без голосов, как раньше. С подсказками (экран
    присылает их всегда) голоса включены, ищутся среди названных имён, а профиль группы пополняется, пока не снята
    галочка (enroll_profile). Ответ может содержать "warnings": например, группы с таким именем ещё нет."""
    import recordings
    import workflow
    warnings = _workflow_start_preflight(audio_path, policy)
    store = recordings.open_store()
    try:
        # до запроса: отказ внутри запуска ниже стал бы «interrupted» без вопроса человеку
        cloud_warnings, _ = _cloud_require(store, audio_path, cloud_answer)
        warnings.extend(cloud_warnings)
        request_id = workflow.create(store, audio_path, policy)
        try:
            job_id = workflow.claim_start(store, request_id)
            request = workflow.get(store, request_id)
        except Exception as ex:
            # T274c-2: запрос уже сохранён, worker не запускался. Пометить его «запуск не подтвердился» (тогда
            # на экране есть «Запустить снова» и «Отменить») и сказать об этом прямо, с номером.
            try:
                marked = workflow.mark_launch_interrupted(store, request_id)   # отмену человека не перезаписывает
            except Exception:
                marked = False
            state = None
            if not marked:
                try:
                    state = workflow.get(store, request_id)["state"]
                except Exception:
                    state = None
            raise WorkflowNotStarted(request_id, ex, marked, state) from ex
        try:
            hints = request["policy"].get("speaker_hints")
            extra = _hint_launch_args(hints)
            start_transcription(request["source"], voices=bool(hints), workflow_job_id=job_id,
                                workflow_context=request["context"], workflow_request_id=request_id,
                                cloud_answer=cloud_answer, **extra)
        except CloudQuestion as ex:
            # папка документов сменилась между проверкой выше и запуском (ссылка перенаправлена): не запущено точно.
            # Запрос закрывается (failed), а не «interrupted»: иначе у него была бы кнопка «Запустить снова», и ответ
            # на новый вопрос дал бы второй запрос (T274f-3). Человек видит и вопрос, и номер с состоянием закрытого.
            try:
                workflow.close_unstarted(store, request_id, (
                    "Папка документов записи изменилась между проверками: человеку задан новый вопрос о документах. "
                    "Этот запрос закрыт, обработка по нему не запускалась."))
            except Exception:
                pass                                    # не закрыт — ниже честно сказано его состояние
            raise CloudQuestion({**ex.question, "closed_request_id": request_id,
                                 "closed_state": _workflow_state(store, request_id)}) from None
        except Exception:
            marked = workflow.mark_launch_interrupted(store, request_id)
            state = "interrupted" if marked else _workflow_state(store, request_id)
            # T274e-1, T274f-1/2: ответ несёт состояние из базы; экран пишет текст по нему, а не по этой ветке
            return {"request_id": request_id, "job_id": job_id, "state": state,
                    "note": ("Исход запуска неизвестен; автоматический повтор отключён." if marked else
                             f"Исход запуска неизвестен; состояние запроса сейчас — «{state}». Обновите экран.")}
        out = {"request_id": request_id, "job_id": job_id, "state": _workflow_state(store, request_id, "starting")}
        if warnings:
            out["warnings"] = warnings
        return out
    finally:
        store.close()


def _workflow_state(store, request_id, fallback="unknown"):
    """Состояние запроса из базы для ответа экрану; прочитать не удалось — `fallback`."""
    import workflow
    try:
        return workflow.get(store, request_id)["state"]
    except Exception:
        return fallback


def workflow_status(request_id):
    import documents
    import product_policy
    import recordings
    import storage
    import transcript
    import workflow
    store = recordings.open_store()
    try:
        request = workflow.get(store, request_id)
        if request["state"] in ("starting", "running", "interrupted") and request["job_id"]:
            request = workflow.observe(store, request_id, _read_job_status(request["job_id"]))
        recording_id = request["recording_id"]
        sync, unresolved, incomplete, has_conspect, unnamed = "not_started", 0, False, False, 1
        source_revision, review_revision, human_verification = None, None, "none"
        if recording_id:
            current = store.get_current(recording_id)
            source_revision, review_revision = current["transcript"]["revision"], current["review"]["revision"]
            # Отметка снимается при правке текста или сомнений, но не от одного номера ревизии разбора.
            if workflow.verification_is_current(store, request_id, recording_id, current):
                human_verification = "confirmed"
            review = current["review"]["payload"]
            unresolved = sum(1 for item in (review.get("review") or []) if transcript.place_unresolved(item))
            quality = current["transcript"]["payload"].get("quality") or {}
            diagnostics = quality.get("asr_diagnostics")
            incomplete = bool(quality.get("asr_incomplete_chunks")) or not isinstance(diagnostics, dict) or not diagnostics
            if isinstance(diagnostics, dict):
                incomplete = incomplete or any(
                    chunk.get("state") in ("error", "empty_unknown") or chunk.get("filtered_all")
                    for stage in diagnostics.values() if isinstance(stage, dict)
                    for chunk in (stage.get("chunks") or []) if isinstance(chunk, dict))
            transcript_snapshot = current["transcript"]["payload"]
            segments = transcript_snapshot.get("segments") or []
            names = transcript_snapshot.get("speaker_names") or {}
            labels = {segment.get("label", segment.get("speaker")) for segment in segments}
            unnamed = (sum(1 for label in labels if not label or not names.get(label)
                           or names[label] == label) if labels and transcript_snapshot.get("names_confirmed") else 1)
            row = store.db.execute("SELECT state FROM document_outbox WHERE recording_id=? "
                                   "ORDER BY document_revision DESC LIMIT 1", (recording_id,)).fetchone()
            sync = row["state"] if row else "not_started"
            if sync == "synced":
                binding = recordings.document_binding(store, recording_id)
                verified = documents.verify_files(store, binding["root_id"], binding["root"])
                entries = [entry for entry in verified["entries"]
                           if entry["recording_id"] == recording_id and entry["kind"] in ("md", "json", "manifest")]
                if len(entries) != 3 or any(entry["status"] != "ok" for entry in entries):
                    sync = "error"
            if request["model_result"] is not None and request["model_task"] is not None:
                conspect_id = str(uuid.uuid5(uuid.UUID(recording_id), "conspect:workflow-" + request_id))
                row = store.db.execute(
                    "SELECT c.current_revision, r.source_revision, o.state FROM conspects c "
                    "JOIN conspect_revisions r ON r.conspect_id=c.conspect_id AND r.revision=c.current_revision "
                    "JOIN conspect_outbox o ON o.conspect_id=r.conspect_id AND o.revision=r.revision "
                    "WHERE c.conspect_id=?", (conspect_id,)).fetchone()
                # Свёртка актуальна, пока совпадает содержание её задания (слова, говорящие, сомнения,
                # цель), а не номера ревизий: показ карточки или пакет её устаревшей не делают.
                has_conspect = bool(row and workflow.content_matches(request, request["model_task"], current))
                if row and row["state"] != "synced":
                    sync = row["state"]
                elif row:
                    locations = store.db.execute(
                        "SELECT f.relative_path, f.confirmed_hash, r.path FROM conspect_file_locations f "
                        "JOIN allowed_roots r USING(root_id) WHERE f.conspect_id=?", (conspect_id,)).fetchall()
                    try:
                        if len(locations) != 2:
                            sync = "error"
                        else:
                            for location in locations:
                                target, exists = documents._read_only_target(
                                    Path(location["path"]), location["relative_path"])
                                if not exists or documents._file_digest(target)[0] != location["confirmed_hash"]:
                                    sync = "error"
                    except (OSError, ValueError):
                        sync = "error"
        execution = {"starting": "running", "processed": "completed",
                     "model_received": "waiting_model"}.get(request["state"], request["state"])
        if execution == "processed":
            execution = "completed"
        if request["policy"]["require_conspect"] and not has_conspect and execution == "completed":
            execution = "waiting_model"
        readiness = product_policy.evaluate(request["policy"], execution=execution, document_sync=sync,
                                            unresolved=unresolved, unnamed_speakers=unnamed,
                                            incomplete=incomplete, conspect=has_conspect,
                                            human_verification=human_verification)
        assessment = {"policy_revision": request["policy_revision"], "recording_id": recording_id,
                      "source_revision": source_revision, "review_revision": review_revision,
                      "readiness": readiness}
        with store._transaction():
            store.current_identity()
            policy_head = workflow.policy_head(store, request_id)
            if policy_head is None or policy_head["policy_revision"] != request["policy_revision"]:
                raise storage.Conflict("политика изменилась во время оценки")
            if recording_id:
                head = recordings.recording_head(store, recording_id)
                if (head is None or head["source_revision"] != source_revision
                        or head["review_revision"] != review_revision):
                    raise storage.Conflict("состояние записи изменилось во время оценки")
            store.db.execute("INSERT OR IGNORE INTO workflow_assessments VALUES (?, ?, ?, ?)",
                             (request_id, storage._hash(assessment), storage._json(assessment), storage._now()))
        public_request = dict(request)
        public_request["model_task"] = bool(request["model_task"])
        public_request["model_result"] = bool(request["model_result"])
        public_request["model_failure"] = None
        if request["model_task"] and request["state"] == "failed":
            failure = store.db.execute(
                "SELECT s.result_json FROM workflow_steps s JOIN workflow_runs r USING(run_id) "
                "WHERE r.request_id=? AND r.kind='model' AND s.state='failed' "
                "ORDER BY s.updated_at DESC LIMIT 1", (request_id,)).fetchone()
            if failure and failure["result_json"]:
                details = storage._loads(failure["result_json"])
                if isinstance(details, dict):
                    public_request["model_failure"] = {
                        "code": details.get("error_code", "model_failed"),
                        "message": details.get("message", "модельный шаг завершился с ошибкой"),
                    }
        return {"request": public_request, "readiness": readiness}
    finally:
        store.close()


def workflow_model_task(request_id, offset=0, limit=1000, *, restart=False):
    """Страница задания модели. restart — явное «начать заново», только с первой страницы.

    Задание версии 4 выдаётся в том виде, какой видит модель (пункты без ID слов), страницами
    по пунктам: offset и limit считают пункты, total_points — их число.
    """
    import model_tasks
    import recordings
    import workflow
    if (type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 2000):
        raise ValueError("неверные границы страницы")
    if restart and offset != 0:
        raise ValueError("начать заново можно только с первой страницы (offset=0)")
    store = recordings.open_store()
    try:
        task = workflow.prepare_model_task(store, request_id, restart=restart)
        if model_tasks.version(task) == 4:
            view = model_tasks.model_view(task)
            total = len(view["points"])
            return {**view, "points": view["points"][offset:offset + limit], "offset": offset,
                    "total_points": total, "total_words": len(task["words"]),
                    "next_offset": offset + limit if offset + limit < total else None}
        total = len(task["words"])
        page = {**task, "words": task["words"][offset:offset + limit], "offset": offset,
                "total_words": total, "next_offset": offset + limit if offset + limit < total else None}
        if "turns" in task:      # на странице — только реплики её слов
            used = {word["turn"] for word in page["words"]}
            page["turns"] = [turn for turn in task["turns"] if turn["turn"] in used]
        return page
    finally:
        store.close()


def workflow_model_result(request_id, result):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        return workflow.accept_model_result(store, request_id, result)
    finally:
        store.close()


def workflow_model_part(request_id, part_index):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        part = workflow.model_part(store, request_id, part_index)
        import model_tasks
        if model_tasks.version(part["task"]) == 4:      # модель и ИИ-агент видят пункты, без ID слов
            part = {**part, "task": model_tasks.model_view(part["task"])}
        return part
    finally:
        store.close()


def workflow_model_part_result(request_id, part_index, result):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        return workflow.accept_model_part(store, request_id, part_index, result)
    finally:
        store.close()


def workflow_execute_model(request_id, *, retry_failed=False, restart=False):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        return workflow.execute_model(store, request_id, retry_failed=retry_failed, restart=restart)
    finally:
        store.close()


def workflow_change_policy(request_id, policy, expected_revision):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        return {"policy_revision": workflow.change_policy(store, request_id, policy, expected_revision)}
    finally:
        store.close()


def workflow_questions(request_id):
    """Показать ограниченный пакет добровольных уточнений без автоматического ответа."""
    import priority
    import recordings
    import storage
    import transcript
    import vocab
    import workflow
    store = recordings.open_store()
    try:
        request = workflow.get(store, request_id)
        budget = request["policy"]["question_budget"]
        if not request["recording_id"] or not budget:
            return {"questions": [], "budget": budget, "recording_id": request["recording_id"]}
        current = store.get_current(request["recording_id"])
        items = [item for item in (current["review"]["payload"].get("review") or [])
                 if transcript.place_unresolved(item) and isinstance(item.get("id"), str)]
        # словарь читается с диска до транзакции базы (T336-4); места — из той же пары, что items
        document = recordings.transcript_document(current["transcript"]["payload"])
        context = vocab.priority_context({**document, "review": current["review"]["payload"].get("review") or []})
        with store._transaction():
            store.current_identity()
            head = recordings.recording_head(store, request["recording_id"])
            policy_head = workflow.policy_head(store, request_id)
            if (head["source_revision"] != current["transcript"]["revision"]
                    or head["review_revision"] != current["review"]["revision"]
                    or policy_head["policy_revision"] != request["policy_revision"]):
                raise storage.Conflict("запись или политика изменились")
            slots = store.db.execute("SELECT slot, question_id FROM workflow_question_slots "
                                     "WHERE request_id=? ORDER BY slot", (request_id,)).fetchall()
            seen = {slot["question_id"] for slot in slots}
            next_slot = max((slot["slot"] for slot in slots), default=0)
            candidates = ()
            if next_slot < budget:
                candidates = sorted((item for item in items if item["id"] not in seen),
                                    key=lambda item: priority.LEVELS.index(priority.assess(item, context)["level"]))
            for item in candidates:
                if next_slot >= budget:
                    break
                if item["id"] not in seen:
                    next_slot += 1
                    store.db.execute("INSERT INTO workflow_question_slots VALUES (?, ?, ?, ?)",
                                     (request_id, next_slot, item["id"], storage._now()))
                    seen.add(item["id"])
            slots = store.db.execute("SELECT question_id FROM workflow_question_slots "
                                     "WHERE request_id=? AND slot<=? ORDER BY slot",
                                     (request_id, budget)).fetchall()
        by_id = {item["id"]: item for item in items}
        selected = [by_id[slot["question_id"]] for slot in slots if slot["question_id"] in by_id]
        questions = [{"id": item.get("id"), "question": "Проверьте текст и говорящего в этом месте.",
                      "text": item.get("text"), "t1": item.get("t1"), "t2": item.get("t2"),
                      "word_ids": item.get("word_ids") or []} for item in selected]
        return {"recording_id": request["recording_id"], "source_revision": current["transcript"]["revision"],
                "review_revision": current["review"]["revision"], "budget": budget,
                "questions": questions, "remaining": max(0, len(items) - len(questions)),
                "note": "Ответы человека обрабатываются отдельно через существующий интерфейс разбора."}
    finally:
        store.close()


def workflow_verification_snapshot(request_id):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        return workflow.verification_snapshot(store, request_id)
    finally:
        store.close()


def workflow_confirm_verification(snapshot):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        return workflow.confirm_verification(store, snapshot)
    finally:
        store.close()


def workflow_abandon_snapshot(request_id):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        return workflow.abandon_snapshot(store, request_id)
    finally:
        store.close()


def workflow_abandon(snapshot):
    import recordings
    import storage
    import workflow
    store = recordings.open_store()
    try:
        try:
            return workflow.abandon(store, snapshot)
        except storage.Busy as ex:
            raise CoreError(_ABANDON_BUSY) from ex         # T274c-3
    finally:
        store.close()


def _workflow_start_preflight(audio_path, policy):
    """Проверки `start_workflow` до создания запроса, без записи (наличие файла проверяет `workflow.create`).
    -> предупреждения для ответа.

    Отдельно — чтобы «Запустить снова» прошло их до отмены прежнего запроса (T274b-2)."""
    import product_policy
    import paths
    warnings = []
    hints = product_policy.resolve(policy).get("speaker_hints")
    if hints and hints["group"]:
        if paths.safe_group(hints["group"]) != hints["group"]:
            raise CoreError("Имя группы может содержать только буквы, цифры, «-» и «_» (без пробелов): "
                            "голоса не включены, ничего не запущено.")
        if hints["group"] not in paths.list_groups():
            warnings.append(f"Группы «{hints['group']}» ещё нет: при обработке она будет создана"
                            + (" и её профиль начнёт пополняться." if hints["enroll_profile"] else "."))
    return warnings


def workflow_launch_again(request_id, allow_cloud_model):
    """«Запустить снова» для запроса, чей запуск не подтвердился (БД-10), одной серверной операцией.

    Сначала прежний запрос отменяется (тот же отказ, что `workflow_abandon`: после него прежний worker не сохранит
    результат и не пополнит профиль голосов), потом создаётся новый запрос с теми же настройками. Проверка и отказ
    — в одной транзакции над прежним запросом: если он уже сдвинулся (поздний статус, запись), нового запроса нет.
    Настройки берутся из прежнего запроса здесь, а не с экрана. Отправка в облако не может появиться сама:
    её включает только явное согласие, и только если прежний запрос её разрешал."""
    if type(allow_cloud_model) is not bool:
        raise ValueError("allow_cloud_model: требуется логическое значение")
    import recordings
    import storage
    import workflow
    store = recordings.open_store()
    try:
        request = workflow.get(store, str(request_id))
        if not request["launch_note"]:
            raise CoreError("Запуск этого запроса уже не в состоянии «не подтвердился»: запускать снова не нужно. "
                            "Обновите экран.")
        policy = dict(request["policy"])
        if allow_cloud_model and not policy.get("allow_cloud_model"):
            raise CoreError("Прежний запрос не разрешал отправку в облако: разрешение само не появляется.")
        policy["allow_cloud_model"] = allow_cloud_model
        source = request["source"]
        # T274b-2: всё, чем новый запуск может отказать до создания запроса, — до отмены прежнего
        _workflow_start_preflight(source, policy)
        try:
            _cloud_require(store, source, None)         # облачная папка без ответа человека (БД-8б): вопрос — до отмены
        except CloudQuestion as ex:
            raise CoreError("Запись лежит в облачной папке, и о её документах человек ещё не решил: прежний запрос "
                            "не отменён, новый не создан. Запустите обработку обычной формой запуска — она задаст "
                            "этот вопрос.") from ex
        if not Path(source).expanduser().is_file():     # тот же отказ, что у workflow.create, но до отмены
            raise CoreError("Файл записи не найден: прежний запрос не отменён, новый не создан.")
        snapshot = workflow.abandon_snapshot(store, request["request_id"])
        if snapshot["state"] != "interrupted":
            raise storage.Conflict("состояние запроса изменилось")
        try:
            workflow.abandon(store, snapshot, reason=(
                "Запуск не подтвердился. Человек нажал «Запустить снова»: этот запрос отменён и заменён новым "
                "запросом с теми же настройками."))
        except storage.Busy as ex:
            raise CoreError(_ABANDON_BUSY) from ex     # T274c-3: прежний запрос не отменён, новый не создан
    finally:
        store.close()
    try:
        result = start_workflow(source, policy)
    except Exception as ex:
        # Прежний запрос уже отменён, и вернуть его нельзя: его worker мог ожить. История говорит правду (T274c-2):
        # новый запрос либо не создан, либо создан, но не запущен (его номер — в ошибке).
        created = getattr(ex, "request_id", None)
        detail = f"{type(ex).__name__}: {str(ex)[:200]}"
        closed = ex.question.get("closed_request_id") if isinstance(ex, CloudQuestion) else None
        if closed:                                     # T274f-3: новый создан и закрыт до запуска вопросом о папке
            state = ex.question.get("closed_state") or "unknown"
            note = (f"этот запрос отменён; новый запрос {closed} закрыт до запуска (состояние «{state}»): "
                    f"папка документов изменилась, нужен ответ человека о документах")
            message = (f"Прежний запрос отменён. Новый запрос {closed} закрыт до запуска (состояние «{state}»): "
                       f"{ex} Запустите обработку обычной формой запуска — она задаст этот вопрос.")
        elif created:
            note = (f"этот запрос отменён; новый запрос {created} сохранён, но обработка не запускалась ({detail})")
            message = f"Прежний запрос отменён. {ex}"
        else:
            note = f"этот запрос отменён, но новый запрос создать не удалось ({detail})"
            message = f"Прежний запрос отменён, но новый не создан: {detail}. Запустите обработку записи заново."
        try:
            _workflow_note_replacement_failed(request["request_id"], note)
        except Exception:
            message += " Историю прежнего запроса исправить не удалось: в ней может стоять «заменён новым»."
        raise CoreError(message) from ex
    result["replaced_request_id"] = request["request_id"]
    return result


_ABANDON_BUSY = ("База занята другой записью (например, пополнением профиля голосов): отмена не выполнена, "
                 "ничего не изменено. Повторите через несколько секунд.")


def _workflow_note_replacement_failed(request_id, note):
    import recordings
    import workflow
    store = recordings.open_store()
    try:
        workflow.set_abandon_reason(store, request_id,
                                    "Запуск не подтвердился. Человек нажал «Запустить снова»: " + note + ".")
    finally:
        store.close()


# ---------- экран: перенесён в core_screen.py (имена прежние, переотдача — в конце файла) ----------


# ---------- конфликты, резерв базы, результаты записи, подтверждение ответов: перенесены в core_conflicts.py (имена прежние, переотдача — в конце файла) ----------


# ---------- статус задач (оставлен в core.py: тесты подменяют job_json и job_status через core) ----------
def live(s, job_id):
    """Статус с вычисленным: сколько идёт задача и текущий этап, давно ли обновлялся файл статуса."""
    s = dict(s)
    now = time.time()
    t0, ts = s.pop("started_ts", None), s.pop("stage_started_ts", None)
    if s.get("state") in ACTIVE:
        if t0:
            s["elapsed_sec"] = round(now - t0)
        if ts:
            s["stage_elapsed_sec"] = round(now - ts)
        try:
            s["since_update_sec"] = round(now - (JOBS / f"{job_id}.json").stat().st_mtime)
        except OSError:
            pass
    return s


def stage_key(s):
    """Состояние и этап без счётчика в конце («поиск речи 12/321») — смена этапа, а не прогресс."""
    return s.get("state"), re.sub(r"\s*\d+/\d+\s*$", "", str(s.get("stage") or ""))


def status(job_id, wait_sec=0, sleep=time.sleep):
    """Статус задачи; при wait_sec>0 ждёт (до 50 с) смены этапа или конца. sleep можно подменить (асинхронно
    это делает server.py через poll())."""
    s = _need(job_id)
    k0 = stage_key(s)
    deadline = time.time() + min(max(int(wait_sec or 0), 0), 50)
    while s.get("state") in ACTIVE and time.time() < deadline:
        sleep(1)
        s2 = job_status(job_id)
        if s2 and s2.get("stage") != "обновляется":
            s = s2
        if stage_key(s) != k0:
            break
    return live(s, job_id)


def list_jobs(limit=10):
    rows = []
    job_files = [p for p in JOBS.glob("*.json") if not p.name.endswith(".voices_debug.json")]
    for p in sorted(job_files, reverse=True)[:limit]:
        s = _read_job_status(p.stem) or {}
        rows.append({"job_id": p.stem, "kind": s.get("kind"), "state": s.get("state"),
                     "stage": s.get("stage"), "progress": s.get("progress"), "file": s.get("file")})
    return rows


def job_json(job_id):
    """(путь к json, путь к md) готовой расшифровки или (None, None)."""
    if isinstance(job_id, str) and job_id.startswith("recording:"):
        s = _recording_reference(job_id)
        return s["json"], s["markdown"]
    s = job_status(job_id)
    if not s or s.get("state") != "done" or "json" not in s:
        return None, None
    return s["json"], s.get("markdown")


def with_card_order(job_id, obj):
    """Что программа отдаёт агенту о карточках (MCP и rt.py), — с номером каждой карточки №N, видимым человеку на
    странице (review_pack.numbered). Пакета нет или запись не найдена — obj без изменений."""
    import review_pack
    try:
        jp, _ = job_json(job_id)
        man = review_pack.manifest(jp) if jp else None
    except (CoreError, OSError, ValueError):
        man = None
    return review_pack.numbered(obj, man) if man else obj


# ---------- чтение стенограммы ----------
def _text_only(s, key):
    """Только реплики с пометками ⟦…⟧ у нерешённых мест; служебные разделы — одной строкой."""
    import transcript
    data = transcript.load(s["json"])
    marks = transcript.doubt_marks(data) if data.get("review") else {}
    if key == "markdown":
        full = transcript.render_md(data)
        body = transcript.render_md(data, text_only=True).rstrip()
        rest = [l[3:] for l in full.split("\n") if l.startswith("## ")]
        if rest:
            body += f"\n\n[без разделов: {', '.join(rest)} — {len(full) - len(body)} симв.; extra=True — полностью]"
        return body
    quality = data.get("quality") or {}
    summary = {k: quality[k] for k in ("asr_incomplete_chunks", "vote3_skipped", "vote3_partial",
                                       "asr2_skipped", "asr3_skipped")
               if quality.get(k)}
    skipped = transcript.overlap_skipped_summary(quality.get("overlap_unmeasured_skipped"))
    if skipped:             # проверенное поле, отрезков не больше десяти (Р255-5)
        summary["overlap_unmeasured_skipped"] = skipped
    if summary:
        data["asr_summary"] = summary
    if quality.get("voices_error"):
        data["voices_error"] = quality["voices_error"]
    for k in ("review", "edits", "quality", "timing"):
        data.pop(k, None)
    segs = []
    for si, seg in enumerate(data.get("segments", [])):
        x = {k: v for k, v in seg.items() if k not in ("words", "text_raw")}
        if marks.get(si):
            x["doubts"] = sorted(set(marks[si].values()))
        segs.append(x)
    data["segments"] = segs
    return json.dumps(data, ensure_ascii=False)


def read_transcript(job_id, fmt="md", offset=0, max_chars=60000, extra=False):
    s = (_recording_reference(job_id) if isinstance(job_id, str) and job_id.startswith("recording:")
         else _need(job_id))
    if s.get("state") != "done":
        raise CoreError(f"Ещё не готово: {s.get('stage')} {s.get('progress', 0)}%")
    key = "report" if "report" in s else ("json" if fmt == "json" else "markdown")
    if key != "report" and not extra and s.get("json"):
        text = _text_only(s, key)
    else:
        if s.get("document_sync", "synced") != "synced":
            raise CoreError("Документы записи ещё не синхронизированы")
        if isinstance(job_id, str) and job_id.startswith("recording:"):
            import recordings
            store = recordings.open_store()
            try:
                binding = recordings.document_binding(store, s["recording_id"])
                doc = store.get_document(s["recording_id"], binding["document_revision"])
                text = doc["json" if key == "json" else "md"].decode("utf-8")
            finally:
                store.close()
        else:
            text = Path(s[key]).read_text(encoding="utf-8")
    part = text[offset:offset + max_chars]
    if offset + max_chars < len(text):
        part += f"\n\n[...продолжение: offset={offset + max_chars}, всего символов {len(text)}]"
    return part


def _done_json(job_id):
    s = (_recording_reference(job_id) if isinstance(job_id, str) and job_id.startswith("recording:")
         else job_status(job_id))
    if not s or s.get("state") != "done" or "json" not in s:
        raise CoreError("Расшифровка не найдена или ещё не готова")
    return s


REASONS = ("asr", "conf", "voice", "overlap", "gender", "missed")


def review_items(job_id, offset=0, limit=40, reasons="", min_sec=0.0, brief=False, status="open", order="source"):
    """Сомнительные места готовой расшифровки (список для смыслового разбора). reasons — через запятую."""
    import transcript
    s = _done_json(job_id)
    want = [r.strip() for r in (reasons or "").split(",") if r.strip()]
    bad = [r for r in want if r not in REASONS]
    if bad:
        raise CoreError(f"неизвестные причины: {', '.join(bad)}; есть: {', '.join(REASONS)}")
    if status not in ("open", "human", "resolved", "all"):
        raise CoreError("status: open, human, resolved или all")
    if order not in ("source", "priority"):
        raise CoreError("order: source или priority")
    limit = max(1, min(int(limit), 200 if brief else 60))
    return transcript.review_list(s["json"], max(0, int(offset)), limit, want, float(min_sec or 0), bool(brief), status,
                                  order=order)


def conversation_hotspots(job_id, limit=20, min_score=0.0):
    """Горячие места разговора готовой расшифровки — только по запросу (hotspots.py).

    Оценка считается при чтении по текущим словам стенограммы и слою quality["interaction"];
    в обоих хранилищах данные читаются через transcript.load. Если слоя нет — available=False
    с причиной. limit — сколько мест показать (самые выраженные, в порядке времени); 0 — все.
    min_score — нижняя граница оценки (0 — стартовый порог hotspots.HOT_SCORE).
    """
    import hotspots
    import storage
    import transcript
    s = _done_json(job_id)
    try:
        limit, min_score = int(limit), float(min_score or 0)
    except (TypeError, ValueError) as ex:
        raise CoreError("limit — целое число, min_score — число от 0 до 1") from ex
    if limit < 0 or not 0 <= min_score <= 1:
        raise CoreError("limit — не меньше 0, min_score — от 0 до 1")
    try:
        data = transcript.load(s["json"])
    except (OSError, ValueError, KeyError, storage.StorageError) as ex:
        raise CoreError(f"Стенограмма недоступна: {type(ex).__name__}") from ex
    threshold = min_score or hotspots.HOT_SCORE
    try:
        found = hotspots.find_hotspots(data, min_score=threshold)
    except hotspots.NoData as ex:
        return {"available": False, "reason_code": ex.code, "reason": f"Нет данных: {ex}", "hotspots": []}
    shown = found
    if limit and len(found) > limit:
        shown = sorted(sorted(found, key=lambda h: -h["score"])[:limit], key=lambda h: h["t1"])
    return {"available": True, "total": len(found), "min_score": threshold,
            "hotspots": [{**h, "time": f"{transcript.hms(h['t1'])}–{transcript.hms(h['t2'])}"} for h in shown],
            "note": hotspots.NOTE}


def build_review_pack(job_id, items=None, rebuild=False, minutes=None):
    """Подготовка карточек без зависимости от MCP или конкретной модели. Пакет уже собран и rebuild не задан —
    порция дописывается в него (PR 17а, только запись в базе; в файлах — отказ). rebuild — полная пересборка
    с проверкой ждущих ответов (17-Б). Пакет другой записи собирается заново. Словарь для приоритета —
    один снимок на вызов: отбор, сортировка и подписи карточек согласованы (S341-4).
    minutes — необязательный режим порции (РАР-5.1, решение 7): число минут от priority.MIN_MINUTES или
    "recommended" (предложение по длительности записи); только для нейтральных карточек. Без него — прежняя
    сборка всех открытых мест."""
    import vocab
    if minutes is not None and items is not None:
        raise CoreError("minutes — только для нейтральных карточек (без items)")
    with vocab.priority_snapshot():
        return _build_review_pack(job_id, items, rebuild, minutes)


def _duration_seconds(data):
    """Длительность записи из поля duration («Ч:ММ:СС») -> секунды или None."""
    parts = str(data.get("duration") or "").split(":")
    try:
        values = [float(x) for x in parts]
    except ValueError:
        return None
    if not 1 <= len(values) <= 3 or any(v < 0 for v in values):
        return None
    total = 0.0
    for v in values:
        total = total * 60 + v
    return total or None


def _portion_places(jp, data, places, context, minutes, rebuild):
    """Места порции по минутам (priority.plan) -> (места в порядке показа, сведения для отчёта). Следующая
    порция — только когда ответы прежних карточек применены и у каждой открытой карточки пакета есть ответ
    (review_pack.portion_gate, и при rebuild). Места, уже стоящие в пакете, в план не берутся; rebuild начинает
    пакет заново: открытые места прежнего пакета с ответом (пропуск, невнесённый ответ) — когда других нет.
    Лимит пакета считает противоречия, которые новый пакет дописывает сам; сверх лимита пропуски от 2 с остаются."""
    import math
    import priority
    import review_pack as P
    recommended = priority.recommended_minutes(_duration_seconds(data))
    if minutes == "recommended":
        if recommended is None:
            raise CoreError(f"длительность записи неизвестна: укажите минуты порции, от {priority.MIN_MINUTES}")
        minutes = recommended
    try:
        minutes = float(minutes)
    except (TypeError, ValueError):
        minutes = math.nan
    if not math.isfinite(minutes) or minutes < priority.MIN_MINUTES:
        raise CoreError(f"minutes — число минут от {priority.MIN_MINUTES} или \"recommended\"")
    import transcript as T
    man = P.manifest(jp)
    if man and man.get("recording_id") and man["recording_id"] != data.get("recording_id"):
        man = None
    handled = set()
    if man:
        store = P.answers_state(jp)
        why = P.portion_gate(store, man, data)
        if why:
            raise CoreError(why)
        states = P.answer_states_of(store, man)
        handled = {it.get("id") for it in man.get("items") or [] if it.get("id") in states}
    if rebuild:
        man = None
    in_pack = {it.get("id") for it in (man or {}).get("items") or []}
    candidates = [place for place in places if place["id"] not in in_pack]
    if rebuild:
        # TR51-8: места с ответом в прежнем пакете (пропуск, ответ, который внести не удалось) — после всех прочих,
        # иначе пересборка снова выдала бы те же первые места и остаток за лимитом не стал бы достижим.
        fresh = [place for place in candidates if place["id"] not in handled]
        candidates = fresh or candidates
    plan = priority.plan(candidates, minutes, seed=str(data.get("recording_id") or ""), context=context,
                         first_portion=not in_pack)
    chosen = [row["id"] for row in plan["selected"]]
    by_id = {place["id"]: place for place in candidates}
    gap = {aid for aid in chosen if priority.assess(by_id[aid], context)["signs"]["long_gap"]}
    room = max(0, P.APPEND_LIMIT - len(in_pack))
    auto = set()
    if not in_pack:
        # TR51-9: новый пакет сам дописывает ожидающие противоречия (review_pack._build_pack) — они в лимите.
        auto = {p.get("id") for p in data.get("review") or [] if T.contradiction_pending(p)}
        room = max(0, room - len(auto - set(chosen)))
    # Сверх лимита выпадают сначала прочие места: противоречия, затем пропуски от 2 с остаются (TR51-8).
    keep = set(sorted(chosen, key=lambda aid: (aid not in auto, aid not in gap))[:room])
    over = [aid for aid in chosen if aid not in keep]
    gaps_over = [aid for aid in over if aid in gap]
    chosen = [aid for aid in chosen if aid in keep]
    number = (((man or {}).get("portion") or {}).get("number") or 0) + 1 if in_pack else 1
    return [by_id[aid] for aid in chosen], {"marker": {"number": number, "minutes": minutes},
        "minutes": minutes, "recommended_minutes": recommended, "first": not in_pack,
        "chosen": chosen, "over_limit": over, "gaps_over_limit": gaps_over}


def _portion_report(jp, info, built):
    """Отчёт порции по тому, что этот вызов действительно записал (built: отчёт build или append_cards):
    гонка с другой сборкой и противоречия, которые пакет дописывает сам, — по факту, не по плану."""
    import priority
    import review_pack as P
    import transcript
    import vocab
    man = P.manifest(jp) or {}
    if "added" in built:
        placed = [row["id"] for row in built["added"]]
    else:
        placed = [it.get("id") for it in man.get("items") or []]
    data = transcript.load(jp)
    context = vocab.priority_context(data)
    places = {place.get("id"): place for place in data.get("review") or []}
    counters = P.pack_counters(jp, man, P.answers_state(jp))
    remaining, overlap = counters["remaining_by_level"], counters["overlap_without_important_word"]
    budget = info["minutes"] * 60.0
    estimate = float(sum(priority.assess(places[aid], context)["seconds"] for aid in placed if aid in places))
    rep = {"number": info["marker"]["number"], "minutes": info["minutes"],
           "recommended_minutes": info["recommended_minutes"],
           "first_portion": info["first"], "placed": placed,
           "not_placed": [aid for aid in info["chosen"] if aid not in placed],
           "outside_plan": [aid for aid in placed if aid not in info["chosen"]],
           "estimate_seconds": estimate, "budget_seconds": budget,
           "overflow_seconds": max(0.0, estimate - budget),
           "remaining_by_level": remaining, "overlap_without_important_word": overlap,
           "pack": counters["pack"],
           "note": "Минуты — оценка труда, не критерий полноты; счётчики показывают объём работы, "
                   "а не правильность стенограммы."}
    if rep["overflow_seconds"]:
        rep["overflow_note"] = (f"Пропуски от {priority.LONG_GAP_SECONDS:g} секунд берутся все: оценка порции "
                                f"больше минут на {rep['overflow_seconds']:.0f} с.")
    if info["over_limit"]:
        rep["over_limit"] = info["over_limit"]
        rep["gaps_over_limit"] = info["gaps_over_limit"]
        rep["over_limit_note"] = (f"Пакет полон ({P.APPEND_LIMIT} карточек): не поместилось {len(info['over_limit'])} "
                                  f"мест порции, из них пропусков от {priority.LONG_GAP_SECONDS:g} секунд — "
                                  f"{len(info['gaps_over_limit'])}. После ответов на эту порцию и «Применить» "
                                  "соберите новый пакет (rebuild) с минутами: пропуски от 2 секунд идут первыми.")
    if sum(remaining.values()) or overlap:
        rep["next"] = ("Следующая порция — после ответов на эту и «Применить»: тот же вызов с minutes. "
                       "Без minutes собираются все открытые места.")
    return rep


def _overlap_card_question(data, place, transcript):
    """Вопрос карточки «Наложение» для места с причиной overlap и сохранённой зоной, иначе None.

    Окно — слова сегмента места, пересекающие зону, и по одному соседу с каждой стороны внутри
    сегмента: то самое расширенное окно, которое сервер проверяет при применении (PR-2). Предвыбор —
    слова, пересекающие любую зону из сохранённых worker интервалов zones (при нескольких зонах без
    слов из промежутка); у старой записи без zones — по охватывающему интервалу start..end.
    Сохранённые flat_indexes относились к плоскому списку сборки до сохранения:
    после _ensure_ids слова сегментов лежат с word_id, а поддакивание из inserts в сегменты не попадает,
    поэтому сопоставление дубля делается явно: плоский список восстанавливается из сегментов с вставками
    по времени, индекс принимается только если слово реально в сегменте места и в окне; отсутствующие
    (вставки) в окно не попадают и генерацию не ломают. Дубль-кандидат —
    тот же приём для duplicate_flat_index, с повторной проверкой повтора в окне; если индекс не
    подтвердился, кандидат ищется заново по окну, как в worker._overlap_zone_hint.
    Говорящий вставки: сегментный, чей сегмент пересекает окно и не равен основному; если таких нет —
    остальные говорящие записи (на двух говорящих — второй), если несколько — выбор человека."""
    zone = place.get("overlap_zone") if isinstance(place.get("overlap_zone"), dict) else None
    if zone is None or "overlap" not in (place.get("reasons") or []):
        return None
    zs, ze = zone.get("start"), zone.get("end")
    if not (transcript._finite_number(zs) and transcript._finite_number(ze) and zs <= ze):
        return None
    zs, ze = float(zs), float(ze)
    # Все зоны наложения места (worker пишет их в zones): предвыбор и окно — по объединению зон,
    # а не по охватывающему интервалу, иначе слова из промежутка между зонами попадают в подсказку.
    zones = [(float(s), float(e)) for s, e in (zone.get("zones") or [])
             if isinstance(s, (int, float)) and isinstance(e, (int, float))
             and not isinstance(s, bool) and not isinstance(e, bool)
             and transcript._finite_number(s) and transcript._finite_number(e) and s <= e]
    zones = zones or [(zs, ze)]
    zs, ze = min(s for s, _ in zones), max(e for _, e in zones)
    found = transcript.place_words(data, place)
    if not found or found[1] or not found[0]:
        return None
    where = {}
    for si, seg in enumerate(data.get("segments") or []):
        for wi, w in enumerate(seg.get("words") or []):
            if w.get("word_id"):
                where[w["word_id"]] = (si, wi)
    place_segs = {where[x][0] for x in found[0] if x in where}
    if len(place_segs) != 1:
        return None
    si = place_segs.pop()
    seg = data["segments"][si]
    ws = seg.get("words") or []

    def hits_zone(w):
        return (transcript._finite_number(w.get("s")) and transcript._finite_number(w.get("e"))
                and any(w["s"] < e and w["e"] > s for s, e in zones))

    hit = [k for k, w in enumerate(ws) if hits_zone(w)]
    if not hit:
        return None
    lo, hi = max(0, hit[0] - 1), min(len(ws) - 1, hit[-1] + 1)      # расширенное окно внутри сегмента
    window_src = ws[lo:hi + 1]
    if any(not isinstance(w.get("word_id"), str) or not w.get("word_id") for w in window_src):
        return None
    window = [{"word_id": w["word_id"], "w": w.get("w", ""), "s": w.get("s"), "e": w.get("e")}
              for w in window_src]
    window_ids = [w["word_id"] for w in window]
    # Восстановленный плоский список: слова сегментов (с word_id) вперемешку с вставками inserts
    # по времени начала — как плоский список сборки до build_replies. Вставка — запись без word_id.
    flat = []
    for sj, sg in enumerate(data.get("segments") or []):
        for w in sg.get("words") or []:
            flat.append({"s": w.get("s") if transcript._finite_number(w.get("s")) else 0.0,
                         "word_id": w.get("word_id"), "seg": sj, "word": w})
        for ins in sg.get("inserts") or []:
            t = ins.get("t") if isinstance(ins, dict) and transcript._finite_number(ins.get("t")) else 0.0
            for n, _token in enumerate(str((ins or {}).get("text") or "").split()):
                flat.append({"s": float(t) + n * 0.001, "word_id": None, "seg": sj, "word": None})
    flat.sort(key=lambda e: e["s"])                     # стабильно: при равном времени — прежний порядок
    seg_of = {w["word_id"]: sj for sj, sg in enumerate(data.get("segments") or [])
              for w in sg.get("words") or [] if w.get("word_id")}

    def mapped(index, require_zone=True):
        """flat[index] -> word_id, только если слово подтвердилось: сегмент места, окно и (require_zone)
        пересечение зоны. Для дубля зона не обязательна: он бывает на границе перед ней."""
        if type(index) is not int or not 0 <= index < len(flat):
            return None
        entry = flat[index]
        wid = entry["word_id"]
        if not wid or entry["seg"] != si or wid not in window_ids:
            return None
        if require_zone and not hits_zone(entry["word"]):
            return None
        return wid

    # Предвыбор по определению — пересечение с зоной (любой из нескольких), а не с охватывающим
    # интервалом: worker сохраняет сами интервалы зон в поле zones, промежуток между ними в предвыбор
    # не попадает. Старая запись без zones — прежнее поведение по одному интервалу.
    preselected = [wid for wid in window_ids if wid in {ws[k]["word_id"] for k in hit}]
    import words as W
    norms = [W.norm_word(w.get("w", "")) for w in window_src]
    # Сначала сохранённый дубль (он мог быть перед зоной), потом поиск по окну.
    duplicate = mapped(zone.get("duplicate_flat_index"), require_zone=False)
    if duplicate is not None:
        at = window_ids.index(duplicate)
        if not (norms[at] and norms[at] in norms[at + 1:]):
            duplicate = None
    if duplicate is None:
        hit_end = max(window_ids.index(ws[k]["word_id"]) for k in hit)
        duplicate = next((window_ids[j] for j in range(0, hit_end + 1)
                          if norms[j] and norms[j] in norms[j + 1:]), None)
    main_speaker = seg.get("speaker")
    w_start = min(w["s"] for w in window_src if transcript._finite_number(w.get("s")))
    w_end = max(w["e"] for w in window_src if transcript._finite_number(w.get("e")))
    intersecting = []
    for sj, sg in enumerate(data.get("segments") or []):
        if sj == si or sg.get("speaker") == main_speaker or sg.get("speaker") in intersecting:
            continue
        if any(transcript._finite_number(w.get("s")) and transcript._finite_number(w.get("e"))
               and w["s"] < w_end and w["e"] > w_start for w in sg.get("words") or []):
            intersecting.append(sg.get("speaker"))
    candidates = list(intersecting)
    for name in list(data.get("speakers") or []) + [s.get("speaker") for s in data.get("segments") or []]:
        if name and name != main_speaker and name not in candidates:
            candidates.append(name)
    speaker = intersecting[0] if len(intersecting) == 1 else (
        candidates[0] if len(candidates) == 1 else None)
    insert_ids = [wid for wid in preselected if wid != duplicate]
    drop_ids = [duplicate] if duplicate else []
    option_speaker = speaker or (candidates[0] if candidates else "")
    return {
        "id": place["id"],
        "question": "Здесь вставка другого говорящего? Отметьте слова вставки и прослушайте фрагмент.",
        "options": [
            {"label": "Применить разметку",
             "decision": {"overlap": {"word_ids": insert_ids, "speaker": option_speaker,
                                      "drop_word_ids": drop_ids}}},
            {"label": "Один говорящий",
             "decision": {"overlap": {"word_ids": [], "speaker": option_speaker,
                                      "drop_word_ids": []}}},
        ],
        "overlap_card": {
            "words": window,
            "segment_speaker": main_speaker,
            "preselected_word_ids": insert_ids,
            "duplicate_word_id": duplicate,
            "speaker_candidates": candidates,
            "speaker": speaker,
            "zone": {"start": zs, "end": ze},
        },
    }


def _build_review_pack(job_id, items, rebuild, minutes=None):
    import review_pack as P
    import transcript
    jp = _done_json(job_id)["json"]
    portion = None
    if items is None:
        import priority

        data = transcript.load(jp)
        import vocab
        context = vocab.priority_context(data)
        places = [place for place in data.get("review", []) if transcript.place_unresolved(place)]
        places.sort(key=lambda place: priority.LEVELS.index(priority.assess(place, context)["level"]))
        if minutes is not None:
            places, portion = _portion_places(jp, data, places, context, minutes, rebuild)
        items = []
        for place in places:
            card = _overlap_card_question(data, place, transcript) or \
                {"id": place["id"], "question": "Проверьте текст и говорящего. При необходимости введите свой ответ.",
                 "options": [{"label": "Оставить как есть", "decision": {}}]}
            if place.get("merged_voice") and place.get("reasons") == ["voice"]:
                card["question"] = "Кто говорит в этом фрагменте? Прослушайте клип и укажите имя."
            items.append(card)
    other, rep = None, None
    if not rebuild and P.manifest(jp):
        try:
            rep = P.append_cards(jp, items, portion=portion and portion.get("marker"))
        except RuntimeError as ex:
            raise CoreError(str(ex)) from ex
        if rep is None:
            other = "открытый пакет относился к другой записи: собран новый, его ответы ушли в архив"
    if rep is None:
        try:
            P.check_rebuild(jp)             # быстрый отказ до резки клипов; build повторяет проверку под замком
            rep = P.build(jp, items, portion=portion and portion.get("marker"))
        except (P.RebuildRefused, P.PortionRefused) as ex:
            raise CoreError(str(ex)) from ex
    if other:
        rep["other_recording"] = other
    if portion is not None:
        rep["portion"] = _portion_report(jp, portion, rep)
    return rep


def start_review_page(job_id, port=8765):
    import review_pack as P
    job = _done_json(job_id)
    jp = job["json"]
    if not P.manifest(jp):
        raise CoreError("Сначала подготовьте карточки: review-build / build_review_pack")
    if not 1 <= int(port) <= 65516:
        raise CoreError("port: от 1 до 65516")
    args = ["--port", str(int(port))]
    if job.get("markdown"):
        args += ["--markdown", job["markdown"]]
    jid = launch("review_page.py", args, jp, "page")
    for _ in range(40):
        s = job_status(jid) or {}
        if s.get("url"):
            return {"job_id": jid, "url": s["url"], "hint": "Откройте адрес в браузере на этом компьютере"}
        if s.get("state") == "error":
            raise CoreError(s.get("error") or "Не удалось запустить страницу")
        time.sleep(0.25)
    raise CoreError(f"Страница ещё запускается; проверьте status {jid}")


def describe_conspect_confirmation(job_id, name):
    """Снимок для подтверждения: хэши обоих файлов связывают разрешение с их содержимым."""
    import hashlib
    jp = Path(_done_json(job_id)["json"])
    import recordings
    store, binding = recordings.open_for_document(jp)
    try:
        saved = recordings.conspect_for_document(jp, name)
        if saved is None:
            raise CoreError("конспект не найден")
        document = store.get_document(
            binding["recording_id"], binding["document_revision"])
        current = store.get_current(binding["recording_id"])
        obj = saved["payload"]
        if obj.get("recording_id") != binding["recording_id"]:
            raise CoreError("конспект относится к другой записи")
        return {"job_id": job_id, "name": name, "recording_id": binding["recording_id"],
                "source_revision": current["transcript"]["revision"],
                "source_hash": hashlib.sha256(document["json"]).hexdigest(),
                "conspect_hash": saved["json_hash"]}
    finally:
        store.close()


def preview_conspect_candidates(job_id, text):
    import conspect
    import transcript
    jp = Path(_done_json(job_id)["json"])
    try:
        data = transcript.load(jp)
        _, report = conspect.link(text, data)
        return report
    except (OSError, ValueError) as ex:
        raise CoreError("не удалось подготовить кандидатов цитат") from ex


MAX_CONSPECT_SELECTIONS = 3


def selected_conspect_confirmation_lines(job_id, name, snapshot, report, selections):
    """Полный ограниченный текст для человека; обрезка важной информации запрещена."""
    import math

    def visible(value, limit):
        if not isinstance(value, str) or not value or len(value) > limit or not value.isprintable():
            raise CoreError("выбор нельзя полностью и безопасно показать человеку")
        return value

    def time_text(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 864000:
            raise CoreError("недопустимое время выбранного места")
        return str(value)

    visible(job_id, 80)
    visible(name, 80)
    revision = snapshot.get("source_revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or not 0 <= revision <= 2**53:
        raise CoreError("недопустимая ревизия источника")
    lines = [f"Новый конспект: {name}", f"Задача: {job_id}, ревизия: {revision}"]
    shown = set()
    for entry in report.get("candidates") or []:
        key = str(entry["quote_index"])
        selection = selections.get(key)
        if selection is None:
            continue
        try:
            option = next(x for x in entry["candidates"] if x["word_ids"] == selection["word_ids"])
            quote = visible(entry["quote"], 120)
            speaker = visible(option["speaker"], 50)
            start, end = time_text(option["t1"]), time_text(option["t2"])
            if len(key) > 8 or not key.isascii() or not key.isdecimal():
                raise CoreError("недопустимый номер цитаты")
            label = (speaker, start, end)
            if entry.get("truncated") or sum(
                    (visible(x["speaker"], 50), time_text(x["t1"]), time_text(x["t2"])) == label
                    for x in entry["candidates"]) != 1:
                raise CoreError("кандидатов нельзя однозначно различить по отображаемым данным")
            lines.append(f"Цитата {key} «{quote}»: {speaker}, {start}–{end} с")
            shown.add(key)
        except (KeyError, TypeError, StopIteration) as ex:
            raise CoreError("выбранный кандидат отсутствует") from ex
    if shown != set(selections):
        raise CoreError("не все выбранные цитаты можно показать человеку")
    lines.append("Создать новый конспект с этими выбранными местами?")
    if any(len(line) > 220 for line in lines) or len("\n".join(lines)) > 1200:
        raise CoreError("список выбора слишком длинный для подтверждения")
    return lines


def prepare_selected_conspect(job_id, name, text, selections):
    import hashlib
    import conspect
    jp = Path(_done_json(job_id)["json"])
    cj, cm = conspect.path_for(jp, name)
    import recordings
    existing = recordings.conspect_for_document(jp, name)
    if existing is not None or cj.exists() or cm.exists():
        raise CoreError("конспект с таким названием уже существует; выберите другое название")
    if not isinstance(selections, dict) or not 1 <= len(selections) <= MAX_CONSPECT_SELECTIONS:
        raise CoreError(f"за одно подтверждение выберите от 1 до {MAX_CONSPECT_SELECTIONS} цитат")
    try:
        import transcript
        data = transcript.load(jp)
        source = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
        obj, report = conspect.link(text, data, selections=selections)
        if len(selections) > report["linked"]:
            raise ValueError("не все выбранные цитаты связаны")
        payload = json.dumps({"text": text, "selections": selections}, ensure_ascii=False, sort_keys=True).encode("utf-8")
        snapshot = {"job_id": job_id, "name": name, "source_hash": hashlib.sha256(source).hexdigest(),
                    "request_hash": hashlib.sha256(payload).hexdigest(), "recording_id": data.get("recording_id"),
                    "source_revision": data.get("source_revision")}
        selected_conspect_confirmation_lines(job_id, name, snapshot, report, selections)
        return snapshot, report
    except (OSError, ValueError, TypeError, StopIteration, KeyError) as ex:
        raise CoreError("выбранные цитаты устарели или недействительны") from ex


def save_selected_conspect(snapshot, text, selections):
    import conspect
    jp = Path(_done_json(snapshot["job_id"])["json"])
    with conspect.write_lock(jp):
        conspect.recover_pending(jp)
        return _save_selected_conspect_locked(snapshot, text, selections)


def _save_selected_conspect_locked(snapshot, text, selections):
    import conspect
    import transcript
    current, _ = prepare_selected_conspect(snapshot["job_id"], snapshot["name"], text, selections)
    if current != snapshot:
        raise CoreError("стенограмма или выбор изменились после подтверждения")
    jp = Path(_done_json(snapshot["job_id"])["json"])
    data = transcript.load(jp)
    obj, report = conspect.link(text, data, selections=selections)
    obj.update(name=snapshot["name"], job_json=str(jp))
    md, render_report = conspect.render(obj, data)
    if prepare_selected_conspect(snapshot["job_id"], snapshot["name"], text, selections)[0] != snapshot:
        raise CoreError("стенограмма или выбор изменились после подтверждения")
    cj, cm = conspect.path_for(jp, snapshot["name"])
    try:
        conspect.write_files(jp, [(cj, json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")),
                                  (cm, md.encode("utf-8"))], create=True)
    except OSError as ex:
        raise CoreError("не удалось полностью сохранить конспект; проверьте файлы результата") from ex
    return {**report, "conspect_json": str(cj), "conspect_md": str(cm),
            "analysis_needs_review": render_report["analysis_needs_review"],
            "assembly_revision": render_report["assembly_revision"],
            "analysis_revision": render_report["analysis_revision"],
            "external_publication": render_report["external_publication"],
            **({"overlap_unchecked": render_report["overlap_unchecked"]}
               if "overlap_unchecked" in render_report else {})}


def confirm_conspect_analysis(snapshot):
    """Записать подтверждение только если файлы не изменились после показа человеку."""
    import conspect
    import recordings
    jp = Path(_done_json(snapshot["job_id"])["json"])
    with conspect.write_lock(jp):
        conspect.recover_pending(jp)
        with recordings.operation_for_document(jp, "human"):
            return _confirm_conspect_analysis_locked(snapshot)


def _confirm_conspect_analysis_locked(snapshot):
    import conspect
    import recordings
    import transcript
    current = describe_conspect_confirmation(snapshot["job_id"], snapshot["name"])
    if current != snapshot:
        raise CoreError("конспект или стенограмма изменились после запроса подтверждения")
    jp = Path(_done_json(snapshot["job_id"])["json"])
    saved = recordings.conspect_for_document(jp, snapshot["name"])
    if saved is not None:
        obj = saved["payload"]
        data = transcript.load(jp)
        conspect.confirm_analysis(obj, data)
        md, _ = conspect.render(obj, data)
        cj, cm = conspect.path_for(jp, snapshot["name"])
        conspect.write_files(jp, [
            (cj, json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")),
            (cm, md.encode("utf-8")),
        ])
        if describe_conspect_confirmation(snapshot["job_id"], snapshot["name"])["source_revision"] \
                != snapshot["source_revision"]:
            raise CoreError("конспект или стенограмма изменились после запроса подтверждения")
        return {"name": snapshot["name"], "source_revision": snapshot["source_revision"],
                "analysis_revision": snapshot["source_revision"], "analysis_needs_review": False,
                "external_publication": "not_tracked"}
    cj, _ = conspect.path_for(jp, snapshot["name"])
    obj = json.loads(cj.read_text(encoding="utf-8"))
    data = json.loads(jp.read_text(encoding="utf-8"))
    conspect.confirm_analysis(obj, data)
    # Повторно проверяем снимок; внешние писатели могут не соблюдать блокировку.
    if describe_conspect_confirmation(snapshot["job_id"], snapshot["name"]) != snapshot:
        raise CoreError("конспект или стенограмма изменились после запроса подтверждения")
    conspect.write_files(jp, [(cj, json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8"))])
    return {"name": snapshot["name"], "source_revision": snapshot["source_revision"],
            "analysis_revision": snapshot["source_revision"], "analysis_needs_review": False,
            "external_publication": "not_tracked"}


def apply_answers(job_id, *, actor="human", seen=None):
    """Применить сохранённые ответы; аудио не удаляется. actor — вид автора решения (MCP — model), seen — метки
    мест, которые видел вход (план Р, раздел 3)."""
    jp, md = job_json(job_id)
    if not jp:
        raise CoreError("Расшифровка не найдена или ещё не готова")
    return core_apply.apply_answers(jp, md, actor=actor, seen=seen)


def review_answers_report(job_id):
    """Ответы по местам пакета (план Р, раздел 3, А7): {version, places: [{id, card, state, state_ru, place_seq,
    why?, answers}], labels {rN: метка}} — для rt review-answers и `--seen`."""
    import review_pack
    jp, _ = job_json(job_id)
    if not jp:
        raise CoreError("Расшифровка не найдена или ещё не готова")
    if not review_pack.manifest(jp):
        raise CoreError("Пакет разбора не собран: review-build")
    return review_pack.places_report(jp)


def review_answers_text(rep):
    """Построчно «№N — состояние — ответы (автор, время, выбор)»; места без ответов не показываются."""
    lines = []
    for row in rep.get("places") or []:
        if row["state"] == "none":
            continue
        answers = []
        for ans in row.get("answers") or []:
            # вариант — с 1, как на карточке (номер 0 — первый вариант, не «нет ответа»)
            what = (f"вариант {ans['option'] + 1}" if type(ans.get("option")) is int else
                    f"«{ans['text']}»" if ans.get("text") else ans.get("kind") or "ответ")
            extra = [ans.get("author") or "", ans.get("ts") or ""]
            if ans.get("choice"):
                extra.append("выбор")
            if ans.get("confirmed"):
                extra.append("подтверждён")
            answers.append(f"{what} ({', '.join(x for x in extra if x)})")
        line = f"№{row.get('card', '?')} — {row['state_ru']} — {'; '.join(answers) or 'нет ответов'}"
        if row.get("why"):
            line += f" — {row['why']}"
        lines.append(line)
    return "\n".join(lines) or "Ответов нет"


def edit_span(job_id, t1, t2, text, speaker="", note="", by=None):
    """Правка отрезка t1–t2 (с): текст и говорящий; без пересборки карточек. Автор by обязателен."""
    import transcript
    try:
        transcript.check_edit_span_author(by)
    except ValueError as ex:
        raise CoreError(str(ex))
    s = _done_json(job_id)
    return edit_span_files(s["json"], s["markdown"], t1, t2, text, speaker or None, note or None, by)


def edit_span_files(jp, md, t1, t2, text, speaker=None, note=None, by=None):
    """Правка отрезка пары файлов. Противоречие решению человека (PR 13б) — не ошибка, а результат
    {"written": false, "contradiction": "rN", "card": "added|updated|unchanged|pending|not_replaced",
    "text": «не записано: …»}: слова не меняются, карточка места встаёт в открытый пакет. Сбой постановки
    карточки — card: not_replaced и `cards_not_replaced`; повтор той же правки её ставит."""
    import review_pack
    import transcript
    try:
        _, rep = transcript.edit_span(jp, md, t1, t2, text, speaker, note, by)
    except ValueError as ex:
        raise CoreError(str(ex))
    rid = rep.get("contradiction")
    if rid:
        try:
            rep["card"] = review_pack.contradiction_cards(jp, [rid]).get(rid, "pending")
        except _card_errors() as ex:
            rep["card"] = "not_replaced"
            rep["cards_not_replaced"] = [{"id": rid, "why": str(ex)}]
        state = rep["card"] if rep["card"] in ("pending", "not_replaced") else "sent"
        rep["text"] = rep.get("text", "") + transcript.CONTRADICTION_NEXT[state].format(rid=rid)
    return rep


def _legacy_anchor_refusals(jp, decisions):
    """S24: решения о словах мест, перенесённых из старых файлов с неверной привязкой, не вносятся.
    -> (остальные решения, [{"id", "why"}]). «Оставить человеку» (status human) и подтверждение внесённого
    ответа (confirm_applied) слов не меняют и проходят."""
    import legacy_anchors
    import recordings
    import transcript
    words = {d.get("id"): d for d in decisions if isinstance(d, dict) and d.get("status") != "human"
             and not d.get("confirm_applied")}
    if not words:
        return decisions, []
    store, binding = recordings.open_for_document(jp, readonly=True)
    try:
        mismatches = legacy_anchors.migration_mismatches(store, binding["recording_id"])
    finally:
        store.close()
    refused = legacy_anchors.card_conflicts(mismatches, transcript.load(jp), words)
    return ([d for d in decisions if not (isinstance(d, dict) and d.get("id") in refused)],
            [{"id": aid, "why": why} for aid, why in refused.items()])


def apply_review_files(jp, md, decisions, by="claude"):
    """Решения по местам разбора (transcript.apply_review); предложения агента по словам или месту человека
    становятся карточками противоречия в открытом пакете (PR 13б): `contradictions`, `cards`."""
    import review_pack
    import transcript
    decisions, anchored = _legacy_anchor_refusals(jp, decisions)
    _, rep = transcript.apply_review(jp, md, decisions, by=by)
    if anchored:
        rep.setdefault("conflicts", []).extend(anchored)
    ids = list(dict.fromkeys(rep.get("contradictions") or []))
    if ids:
        rep["contradictions"] = ids
        try:
            rep["cards"] = review_pack.contradiction_cards(jp, ids)
        except _card_errors() as ex:
            # решения уже записаны: сбой постановки карточек — в отчёт; повтор решения или сборка их поставят
            rep["cards"] = {rid: "not_replaced" for rid in ids}
            rep["cards_not_replaced"] = [{"id": rid, "why": str(ex)} for rid in ids]
    return rep


def reopen_review(job_id, ids):
    """Снова открыть места разбора (через запятую или списком)."""
    import transcript
    s = _done_json(job_id)
    ids = [x.strip() for x in (ids.split(",") if isinstance(ids, str) else ids) if str(x).strip()]
    if not ids:
        raise CoreError("укажите id мест, например r57,r88")
    _, rep = transcript.reopen(s["json"], s["markdown"], ids)
    return rep


# ---------- настройки, группы, профили ----------
def _hypotheses_summary():
    import hypstore
    return hypstore.summary(settings.load_config())


def leftovers_summary():
    """Остатки после обрывов для самопроверки (БД-9а, только список). Сбой поиска самопроверку не роняет, а
    называется в ответе."""
    try:
        return leftovers_report()
    except Exception as ex:          # самопроверка показывает и сбой этой части, как у морфологии
        return {"error": f"{type(ex).__name__}: {ex}"[:300]}


def settings_info():
    import recordings
    import storage
    result = {"data_dir": str(paths.DATA_DIR), "config_file": str(paths.CONFIG_FILE),
              "overrides": settings.load_overrides(), "effective": settings.load_config(),
              "recording_backend": "sqlite", "groups": paths.list_groups(),
              # объём гипотез моделей (те же числа, что у очистки без отбора): записи с гипотезами, прогоны, байты
              "hypotheses": _hypotheses_summary()}
    try:    # БД-8а: папка данных или резервов в облаке или на сетевом диске — предупреждение, не отказ
        import cloudpaths
        found = cloudpaths.data_dir_warnings(paths.DATA_DIR)
    except Exception:
        found = []
    if found:
        result["data_dir_warnings"] = found
    if paths.STATE_DB.is_file():
        try:
            store = recordings.open_store()
            try:
                result["recording_identity"] = store.current_identity()
            finally:
                store.close()
        except (OSError, storage.StorageError) as ex:
            result["recording_store_error"] = str(ex)
    return result


# ---------- голоса: перенесены в core_voices.py (имена прежние, переотдача — в конце файла) ----------


# ---------- данные: выполнение (решение человека принимает слой управления) ----------
def _data(fn, *a):
    try:
        return fn(*a)
    except RuntimeError as ex:
        raise CoreError(str(ex)) from ex


def do_export(group="", dest_dir="", with_jobs=False):
    return _data(data_io.export_data, dest_dir or None, group or None, with_jobs)


def do_import(zip_path, mode="merge", apply=False):
    return _data(data_io.import_data, zip_path, mode, apply)


def do_delete_group(group, confirm="", permanent=False):
    return _data(data_io.delete_group, group, confirm, permanent)


def do_cleanup(days=30, apply=False):
    return data_io.cleanup_jobs(days, apply)


HYPOTHESES_CLEANUP_LIST_LIMIT = 25     # строк перечня записей в окне подтверждения; в отчёте — все


def do_cleanup_hypotheses(unit_id="", older_than_days=None, apply=False, recording_id=""):
    """Очистка гипотез (data_io.cleanup_hypotheses). В отчёте "recordings" — записи с названием и датой,
    "recordings_text" — те же записи строками «название — дата (номер)» для человека."""
    import hypstore
    import storage
    try:
        report = data_io.cleanup_hypotheses(unit_id or None, older_than_days, apply, recording_id or None)
        report["recordings_text"] = [hypstore.entry_text(entry) for entry in report.get("recordings") or []]
        return report
    except ValueError as ex:
        raise CoreError(str(ex)) from ex
    except storage.StorageError as ex:
        raise CoreError(f"База записей недоступна: {say_error(ex)}") from ex


# ---------- описание действия для человека (без выполнения) ----------
def describe_export(group="", dest_dir="", with_jobs=False):
    groups = [paths.safe_group(group)] if group else paths.list_groups()
    return ["Выгрузка архива с ГОЛОСОВЫМИ ОТПЕЧАТКАМИ (биометрия) и словарями.",
            f"Группы: {', '.join(groups) or '—'}",
            f"Статусы задач: {'да' if with_jobs else 'нет'}",
            f"Куда: {dest_dir or str(paths.DATA_DIR / 'exports')}"]


def describe_import(zip_path, mode="merge"):
    rep = do_import(zip_path, mode, False)            # только отчёт, ничего не меняется
    lines = [f"Загрузка архива {Path(zip_path).name}, режим: {mode}."]
    for g, r in rep.get("groups", {}).items():
        lines.append(f"Группа «{g}»: {r.get('action')}; словарь: {r.get('vocab', '—')}; голоса: {r.get('voices', '—')}")
    if mode == "replace":
        lines.append("Прежняя версия заменяемой группы уйдёт в резервную копию.")
    return lines


def describe_delete(group, permanent=False):
    g = paths.safe_group(group)
    gd = paths.group_dir(g)
    if not gd.is_dir():
        raise CoreError(f"Группа «{group}» не найдена (есть: {', '.join(paths.list_groups())})")
    n = sum(1 for _ in gd.rglob("*") if _.is_file())
    return [f"Удаление группы «{g}» (файлов: {n}).",
            "НАВСЕГДА: восстановить будет нельзя." if permanent else "Папка будет перенесена в _deleted (можно вернуть)."]


def describe_cleanup(days=30):
    r = do_cleanup(days, False)
    return [f"Удаление статусов и логов задач старше {days} дн.: файлов {r['files']}, {r['bytes'] // 1024} КБ."]


def describe_cleanup_hypotheses(unit_id="", older_than_days=None, recording_id=""):
    r = do_cleanup_hypotheses(unit_id, older_than_days, False, recording_id)
    db = r["database"]
    named = r["recordings_text"]
    if recording_id:
        scope = f"записи {named[0]}" if named else f"записи (номер {recording_id})"
    else:
        scope = f"звука {unit_id}" if unit_id else "всех записей"
    age = f", старше {older_than_days} дн." if older_than_days is not None else ""
    lines = [f"Удаление сохранённых гипотез моделей (полный текст записей) {scope}{age}: "
             f"в базе — прогонов {db['runs']}, записей {db['recordings']}, {db['bytes'] // 1024} КБ."]
    if not recording_id and named:
        limit = HYPOTHESES_CLEANUP_LIST_LIMIT
        shown = named if len(named) <= limit else named[:limit - 1]
        lines.append("Записи:")
        lines.extend(f"— {line}" for line in shown)
        if len(shown) < len(named):
            lines.append(f"— и ещё записей: {len(named) - len(shown)} (полный перечень — в отчёте без apply)")
    if r["files"]:
        lines.append(f"Прежние файлы гипотез: {r['files']}, звуков {r['units']}, {r['bytes'] // 1024} КБ.")
    lines.append("Стенограммы, конспекты, аудио и статусы задач не затрагиваются. Удалённое не восстановить.")
    return lines


# ---------- голоса: перенесены в core_voices.py, имена прежние ----------
from core_voices import (  # noqa: E402,F401
    REFRESH_MEANINGS,
    _speaker_voice_summary,
    _voice_hash,
    _voice_job_map,
    _voice_vocab_context,
    backup_voice_profile,
    backup_voice_profiles,
    prepare_voice_action,
    preview_voice_learning,
    revoke_voice_source,
    set_voice_auto_learn,
    set_voice_quality_policy,
    start_voice_update,
    voice_action_lines,
    voice_profiles,
    voice_quality,
    voice_refresh_plan,
)


# ---------- экран: перенесён в core_screen.py, имена прежние ----------
from core_screen import (  # noqa: E402,F401
    _conspect_screen_sections,
    prepare_restore_snapshot,
    quote_repair_state,
    quote_repair_view,
    read_recording_revision,
    recording_conspects,
    recording_revisions,
    restore_recording_revision,
    workflow_list,
    workflow_repair_quotes,
    workflow_repair_quotes_info,
    workflow_repair_quotes_prepare,
)


# ---------- конфликты внешней правки и др.: перенесены в core_conflicts.py, имена прежние ----------
from core_conflicts import (  # noqa: E402,F401
    CONFLICT_DIFF_CELLS,
    CONFLICT_DIFF_WORK,
    CONFLICT_PREVIEW_CHARS,
    CONFLICT_SCOPES,
    CONFLICT_SHOWN_CHARS,
    CONFLICT_SHOWN_LINES,
    _CONFLICT_COLUMNS,
    _CONFLICT_SQL,
    _KNOWN_CONFLICTS,
    _WIDE_SPACES,
    _ZERO_WIDTH,
    _also_replaced,
    _anchors,
    _answer_confirmation_hash,
    _conflict_facts,
    _conflict_item,
    _conflict_row,
    _conflict_rows,
    _copy_name,
    _copy_problem,
    _damaged_copies_warning,
    _decode_copy,
    _diff_lines,
    _effect,
    _eol_names,
    _failure_reason,
    _file_at,
    _file_notes,
    _file_outcome,
    _file_words,
    _invisible_note,
    _is_journal_stop,
    _journal_blockers,
    _journal_reason,
    _lines,
    _listed_program_version,
    _missing_text,
    _next_step,
    _not_written_warning,
    _observed_bytes,
    _present,
    _program_version,
    _queue_unfinished,
    _real_case,
    _recording_reference,
    _refusal,
    _replace_file,
    _resolve_for_agent,
    _same_object,
    _set_stops,
    _show_text,
    _shown_file,
    _stops_words,
    _unresolvable_wait,
    _view,
    _waits_for,
    _write_and_report,
    backup_destination_check,
    backup_destination_warning,
    backup_store,
    confirm_review_answers,
    conflict_copy,
    explain_error,
    find_recording_results,
    inspect_backup,
    leftovers_report,
    list_all_conflicts,
    list_conspect_conflicts,
    list_document_conflicts,
    prepare_answer_confirmation,
    preview_conflict,
    read_recording_result,
    replace_conflict_file,
    replacement_effect,
    resolve_conspect_conflict,
    resolve_document_conflict,
    restore_from_backup,
    retry_conflict_file,
    say_error,
    sync_recording_documents,
)


from core_apply import (  # noqa: E402,F401
    REFRESH_OUTCOMES,
    _answer_item_sources,
    _answer_revision_conflicts,
    _answer_source_snapshot,
    _answers_refreshed,
    _answers_synced,
    _card_errors,
    _legacy_anchor_conflicts,
    _merge_free_reports,
    _replace_open_cards,
    _require_answers_written,
    refresh_unapplicable_cards,
)
