"""БД-4(а): проверка целостности базы записей (PRAGMA quick_check) один раз на процесс и запрет записи при провале.

quick_check проверяет строение файла (страницы, деревья, свободные списки), без проверки индексов против таблиц —
поэтому он заметно быстрее integrity_check (синтетика 119 МБ: около 0,25 с). Глубже копию проверяет validate_copy,
но только у резервов. Проверка идёт при первом открытии главной базы (paths.STATE_DB) на запись в этом процессе и
при запуске экрана; self_check проверяет заново. Ключ — путь и идентификатор файла: восстановленная база — другой
файл, её проверка начинается заново.

Провал — запись в главную базу отклоняется (StorageError по-русски), чтение работает: человек может посмотреть
и выгрузить. Провал — только ответ SQLite о нарушенном строении файла (quick_check не «ok», коды SQLITE_CORRUPT и
SQLITE_NOTADB); перед тем как запомнить провал, проверка повторяется. Занятость базы, ошибка открытия и ошибка
чтения диска — не провал: проверка повторится при следующем открытии (S264-2). Но и не успех: если файл не открылся
или не прочитался, эта запись откладывается (Unverified, T266-17); занятость — не отказ, очередь SQLite.
Итог привязан к файлу, который проверялся: ключ берётся до и после проверки, при замене файла посреди неё итог не
запоминается, проверка повторяется (T264-5).

Чтение — живым читателем storage._connect_live_readonly (mode=ro, БД-2): основной файл и -wal не меняются, рядом
может появиться или измениться -shm (на закрытой базе — ещё пустой -wal), их убирает следующее закрытие соединения
на запись. Другие файлы баз (резервы, базы тестов и лаборатории) этот модуль не трогает.
"""
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import buildinfo
import storage

LIMIT = 5                        # сколько первых сообщений quick_check хранить: для причины достаточно
_LOCK = threading.Lock()
_RESULTS = {}                    # ключ файла -> итог проверки (только провал или успех; занятость не хранится)
_RESTORE = buildinfo.program_hint("rt.py", "db-restore РЕЗЕРВ.sqlite3")    # восстановление: терминал и команда

DAMAGED_TEXT = ("База записей не прошла проверку целостности (quick_check): файл базы повреждён. Запись в неё "
                "остановлена, чтобы не испортить данные сильнее; чтение работает. Не удаляйте файлы базы "
                "(state.sqlite3 и рядом -wal, -shm). Восстановите базу из резерва командой "
                f"{_RESTORE} (экран восстанавливать не умеет). Резерв программы "
                "(кнопка «Создать резерв», rt.py db-backup) в этом состоянии не создаётся (S264-3): "
                "чтобы сохранить то, что есть, закройте программу (приложение ИИ-агента, локальный экран, команды rt.py) и скопируйте папку данных "
                "целиком; затем попросите помощи. После восстановления перезапустите программу.")


UNVERIFIED_TEXT = ("Базу записей не удалось проверить перед записью: файл не открылся или не прочитался (права "
                   "доступа, диск, файл на время занят другой программой). Запись отложена, чтобы не писать в базу, "
                   "которую не удалось прочитать; повторите действие. Если повторяется — перезапустите программу "
                   "или попросите помощи.")

REFUSED_TEXT = ("Раньше в этом процессе база записей не прошла проверку целостности, и запись в неё остановлена до "
                "перезапуска программы; свежая проверка сейчас прошла. Перезапустите программу: база будет проверена "
                "заново. Если и тогда проверка не пройдёт — восстановите базу из резерва командой "
                f"{_RESTORE} или попросите помощи.")
# T264b-1: тот же запрет, когда свежая проверка не выполнена (база занята или не прочиталась)
REFUSED_UNCHECKED_TEXT = ("Раньше в этом процессе база записей не прошла проверку целостности, и запись в неё "
                          "остановлена до перезапуска программы; свежая проверка сейчас не выполнена (база занята "
                          "или не прочиталась). Перезапустите программу: база будет проверена заново. Если и тогда "
                          "проверка не пройдёт — восстановите базу из резерва командой "
                          f"{_RESTORE} или попросите помощи.")


class Damaged(storage.StorageError):
    """Главная база не прошла quick_check: запись в неё отклоняется."""


class Unverified(storage.StorageError):
    """Главную базу не удалось проверить (файл не открылся или не прочитался): эта запись откладывается."""


def _main_db():
    import paths
    return Path(paths.STATE_DB)


def _key(path):
    """Путь, идентификатор файла и время его создания (где оно есть: номер файла может достаться новому файлу).
    None — файла нет."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(str(path))), st.st_dev, st.st_ino,
            getattr(st, "st_birthtime_ns", None) or getattr(st, "st_birthtime", None))


def is_main_db(path):
    """path — главная база программы (paths.STATE_DB); None означает её же."""
    if path is None:
        return True
    return os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(os.path.abspath(str(_main_db())))


# Первичные коды SQLite, которые означают нарушенное строение файла (S264-2). Остальные ошибки чтения — сбой
# диска, файл на секунду держит антивирус или индексатор — не повреждение: проверка повторится.
SQLITE_CORRUPT = 11
SQLITE_NOTADB = 26
_DAMAGE_WORDS = ("malformed", "not a database")


def _is_damage(exc):
    """True — SQLite сам сообщил о нарушенном строении файла; иначе (в том числе exc=None) — нет."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) in (SQLITE_CORRUPT, SQLITE_NOTADB)
    text = str(exc).lower()                   # без кода (старый Python): по тексту SQLite
    return any(word in text for word in _DAMAGE_WORDS)


def quick_check(path):
    """Проверить файл базы только чтением. -> {"ok": True|False|None, "messages": [...], "seconds": float}.

    ok=None — проверить не удалось (база занята, файл не открылся): это не повреждение."""
    started = time.perf_counter()
    try:
        db = storage._connect_live_readonly(path)     # живая база: обычное mode=ro (БД-2), не снимок
    except storage.Busy:
        return {"ok": None, "reason": "busy", "messages": [], "seconds": round(time.perf_counter() - started, 3)}
    except storage.UnsupportedSchema as exc:   # первое же чтение отказало: «file is not a database» и подобное
        cause = exc.__cause__
        if not _is_damage(cause):              # ошибка чтения диска, файл держит другая программа — не повреждение
            return {"ok": None, "reason": "read", "messages": [type(cause or exc).__name__],
                    "seconds": round(time.perf_counter() - started, 3)}
        return {"ok": False, "messages": [str(cause or exc)[:300]],
                "seconds": round(time.perf_counter() - started, 3)}
    except (storage.StorageError, ValueError, OSError) as exc:
        return {"ok": None, "reason": "open", "messages": [type(exc).__name__],
                "seconds": round(time.perf_counter() - started, 3)}
    try:
        rows = [row[0] for row in db.execute(f"PRAGMA quick_check({LIMIT})").fetchall()]
        ok = rows == ["ok"]
        result = {"ok": ok, "messages": [] if ok else [str(item)[:300] for item in rows[:LIMIT]]}
    except sqlite3.DatabaseError as exc:
        if storage._is_busy(exc):
            result = {"ok": None, "reason": "busy", "messages": []}
        elif _is_damage(exc):                  # «file is not a database», «malformed»: строение файла нарушено
            result = {"ok": False, "messages": [str(exc)[:300]]}
        else:                                  # «disk I/O error» и подобное: проверить не удалось (S264-2)
            result = {"ok": None, "reason": "read", "messages": [type(exc).__name__]}
    finally:
        db.close()
    result["seconds"] = round(time.perf_counter() - started, 3)
    return result


def _checked(path):
    """quick_check, а провал — ещё раз: провал запоминается до перезапуска (S264-2)."""
    result = quick_check(path)
    if result["ok"] is False:
        again = quick_check(path)
        if again["ok"] is not False:
            result = again
    return result


def _checked_file(path, attempts=3):
    """_checked для одного и того же файла (T264-5): ключ до и после проверки совпадает.
    -> (ключ, итог); (None, None) — файла нет. Файл менялся при каждой попытке — итог ok=None без ключа."""
    for _ in range(attempts):
        before = _key(path)
        if before is None:
            return None, None
        result = _checked(path)
        if _key(path) == before:
            return before, result
    return None, {"ok": None, "reason": "changing", "messages": [], "seconds": result["seconds"]}


def ensure_checked(path=None):
    """Итог проверки главной базы для этого процесса: проверить, если этот файл ещё не проверялся.

    -> итог quick_check с полем checked_at или None (файла нет). Не главную базу не проверяет (None)."""
    if not is_main_db(path):
        return None
    path = _main_db() if path is None else Path(path)
    key = _key(path)
    if key is None:
        return None
    with _LOCK:
        known = _RESULTS.get(key)
        if known is not None:
            return dict(known)
        checked_key, result = _checked_file(path)
        if result is None:
            return None
        result["checked_at"] = datetime.now(timezone.utc).isoformat()
        if result["ok"] is not None and checked_key is not None:   # занятость не запоминаем: проверит снова
            _RESULTS[checked_key] = result
        return dict(result)


def require_writable(path=None):
    """Отказ Damaged, если главная база не прошла проверку в этом процессе; Unverified — если проверить её не удалось
    (файл не открылся или не прочитался; занятость — не отказ). Другие файлы — без проверки."""
    result = ensure_checked(path)
    if result is None:
        return
    if result["ok"] is False:
        raise Damaged(DAMAGED_TEXT)
    if result["ok"] is None and result.get("reason") in ("open", "read", "changing"):
        raise Unverified(UNVERIFIED_TEXT)


def state(path=None):
    """Что известно процессу о главной базе, без новой проверки: None — ещё не проверялась или файла нет."""
    if not is_main_db(path):
        return None
    key = _key(_main_db() if path is None else Path(path))
    with _LOCK:
        known = _RESULTS.get(key) if key is not None else None
        return dict(known) if known is not None else None


def view(path=None):
    """Для экрана и агента: {"checked": bool, "ok": ..., "message": текст или None} без путей."""
    known = state(path)
    if known is None:
        return {"checked": False, "ok": None, "message": None}
    return {"checked": True, "ok": known["ok"], "seconds": known.get("seconds"),
            "message": DAMAGED_TEXT if known["ok"] is False else None}


def self_check_report():
    """Часть самопроверки: свежий quick_check главной базы (не из памяти процесса)."""
    path = _main_db()
    if not path.is_file():
        return {"ok": True, "state": "absent", "note": "базы записей нет — проверять нечего"}
    key, result = _checked_file(path)
    if result is None:
        return {"ok": True, "state": "absent", "note": "базы записей нет — проверять нечего"}
    with _LOCK:
        known = _RESULTS.get(key) if key is not None else None
        if result["ok"] is False and key is not None:   # T264-3: провал виден не только в отчёте — запись тоже стоит
            _RESULTS[key] = {**result, "checked_at": datetime.now(timezone.utc).isoformat()}
    if known is None and key is None:             # файл не открылся: запрет мог запомниться по прежнему ключу
        current = _key(path)
        with _LOCK:
            known = _RESULTS.get(current) if current is not None else None
    if result["ok"] is not False and known is not None and known["ok"] is False:
        # T264-1, T264b-1: свежая проверка прошла или не выполнена, но запрет записи этого процесса остаётся до
        # перезапуска — не «всё в порядке» и не «просто занята»
        return {"ok": False, "state": "refused", "seconds": result["seconds"],
                "note": REFUSED_TEXT if result["ok"] else REFUSED_UNCHECKED_TEXT}
    if result["ok"] is None and result.get("reason") == "busy":
        return {"ok": True, "state": "not_checked", "seconds": result["seconds"],
                "note": "база занята — проверка не выполнена, повторите позже"}
    if result["ok"] is None:
        return {"ok": False, "state": "unreadable", "seconds": result["seconds"],
                "note": "файл базы не открылся или не прочитался для проверки (права доступа, путь, диск или "
                        "файл на время занят другой программой)"}
    out = {"ok": result["ok"], "state": "ok" if result["ok"] else "damaged", "seconds": result["seconds"]}
    if not result["ok"]:
        out["messages"] = result["messages"]
        out["note"] = DAMAGED_TEXT
    return out


def _forget_all():
    """Для тестов: забыть итоги проверок этого процесса."""
    with _LOCK:
        _RESULTS.clear()
