"""Очередь тяжёлых задач: одновременно — не больше max_heavy_jobs (config.json, по умолчанию 2) задач,
которые сильно грузят процессор и видеокарту (расшифровка, тест скорости, пересчёт профилей голосов).

Места — файлы jobs/slots/slot<N>.lock с блокировкой ОС: место освобождается само, когда процесс
завершается или его отменяют (cancel_job), даже аварийно. Задача без места ждёт в состоянии queued.
"""
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path


def _try_lock(f):
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


try_lock = _try_lock


@contextmanager
def file_lock(path, poll=0.05, timeout=60):
    """Межпроцессная блокировка короткой записи; закрытие файла освобождает lock."""
    deadline = time.monotonic() + timeout
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        while not _try_lock(f):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"не удалось получить блокировку {path.name}")
            time.sleep(poll)
        yield


def acquire(jobs_dir, limit, status=None, job_id=None, poll=2.0):
    """Ждёт место; limit может быть функцией для чтения актуального ограничения."""
    d = Path(jobs_dir) / "slots"
    d.mkdir(parents=True, exist_ok=True)
    shown = None
    while True:
        held = []
        chosen = None
        owners = []
        try:
            # Все новые участники проверяют занятость и занимают место под одной блокировкой.
            with file_lock(d / "allocation.lock"):
                current_limit = max(1, int((limit() if callable(limit) else limit) or 1))
                numbers = set()
                for path in d.glob("slot*.lock"):
                    match = re.fullmatch(r"slot([0-9]+)\.lock", path.name)
                    if match:
                        numbers.add(int(match.group(1)))
                busy = 0
                for n in sorted(numbers):
                    f = open(d / f"slot{n}.lock", "a+")
                    if _try_lock(f):
                        held.append((n, f))
                    else:
                        f.close()
                        busy += 1
                        try:
                            owners.append((d / f"slot{n}.owner").read_text(encoding="utf-8").strip())
                        except OSError:
                            pass
                if busy < current_limit:
                    if held:
                        n, chosen = held.pop(0)
                    else:
                        # Нет свободного существующего файла: создаём первый отсутствующий.
                        n = 0
                        while n in numbers:
                            n += 1
                        chosen = open(d / f"slot{n}.lock", "a+")
                        if not _try_lock(chosen):
                            chosen.close()
                            chosen = None
                            raise RuntimeError("слот неожиданно занят при распределении")
                    try:
                        (d / f"slot{n}.owner").write_text(f"{job_id or os.getpid()}", encoding="utf-8")
                    except BaseException:
                        chosen.close()
                        chosen = None
                        raise
        finally:
            for _, f in held:
                f.close()
        if chosen is not None:
            return chosen
        if status is not None:
            msg = f"в очереди: заняты {busy} из {current_limit} мест ({', '.join(owners)})"
            if msg != shown:
                status.set(state="queued", stage=msg, progress=0)
                shown = msg
        time.sleep(poll)
