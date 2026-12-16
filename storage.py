"""Хранилище записей, ревизий разбора, документов и свёрток в SQLite."""

import copy
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import uuid
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


SCHEMA_VERSION = 5
REVIEW_EVENTS_COLUMNS = frozenset(("recording_id", "seq", "event_json", "review_revision", "origin",
                                   "operation_id", "created_at"))
HYPOTHESES_COLUMNS = frozenset(("run_id", "recording_id", "sound_id", "job_id", "format", "record_json",
                                "size_bytes", "created_at"))
CLOUD_DECISIONS_COLUMNS = frozenset(("scope", "key", "client", "decision", "basis", "how", "decided_at"))
DOCUMENT_BLOB_FIELDS = ("md", "json", "manifest", "archive_manifest")


TRANSCRIPT_FIELDS = frozenset(("file", "duration", "speakers", "speaker_names",
                               "names_source", "names_confirmed", "segments",
                               "quality", "edits", "vocab_suggestions", "title", "recorded_at", "recorded_timezone",
                               "container", "codec", "audio_sha256", "audio_available", "speaker_naming"))
# Ответы и решения по карточкам — строки review_answers/review_decisions (блок Р, Р2+Р3); в снимке разбора их нет,
# итог — список decisions и in_force в undo.review_pack.
REVIEW_FIELDS = frozenset(("review", "review_done", "questions", "undo", "question_version"))
ACTOR_KINDS = frozenset(("human", "model", "system", "unknown"))
KEEP_ANNOTATION = object()
# События карточек отдельны от ревизий разбора.
REVIEW_EVENTS_DDL = """CREATE TABLE review_events (
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            seq INTEGER NOT NULL CHECK(seq >= 1),
            event_json TEXT NOT NULL,
            review_revision INTEGER NOT NULL CHECK(review_revision >= 1),
            origin TEXT NOT NULL CHECK(origin = 'page'),
            operation_id TEXT NOT NULL REFERENCES operations(operation_id),
            created_at TEXT NOT NULL,
            PRIMARY KEY(recording_id, seq))"""
MAX_REVIEW_EVENT_BYTES = 16384
# Гипотезы моделей (Г-1, РАР-4.2): запись hyp-2 одного прогона расшифровки — часть записи. Удалить запись, не
# удалив её гипотезы, нельзя: внешний ключ (сторож будущего удаления записи, tests/test_hypotheses_db.py).
# Машинные данные: операций и ревизий не создают; удаляются только очисткой гипотез после подтверждения человеком.
HYPOTHESES_DDL = """CREATE TABLE hypotheses (
            run_id TEXT PRIMARY KEY,
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            sound_id TEXT NOT NULL CHECK(length(sound_id) = 12),
            job_id TEXT,
            format TEXT NOT NULL,
            record_json TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
            created_at TEXT NOT NULL)"""
HYPOTHESES_INDEX_DDL = "CREATE INDEX hypotheses_by_recording ON hypotheses(recording_id)"
# Ответы человека «класть документы рядом с аудио в облачной папке» (БД-8б): за папкой с аудио (scope folder,
# key — папка) или за всем облаком клиента (scope client, key — имя клиента). Хранится только «да»: ответ «нет»
# не записывается, при следующем запуске вопрос повторится.
CLOUD_DECISIONS_DDL = """CREATE TABLE cloud_decisions (
            scope TEXT NOT NULL CHECK(scope IN ('folder', 'client')),
            key TEXT NOT NULL CHECK(length(key) > 0),
            client TEXT NOT NULL,
            decision TEXT NOT NULL CHECK(decision = 'files'),
            basis TEXT NOT NULL,
            how TEXT NOT NULL CHECK(how IN ('dialog', 'terminal', 'screen')),
            decided_at TEXT NOT NULL,
            PRIMARY KEY(scope, key))"""
# Блок Р (Р1): ответы, решения и пространство — в v5 с первой рабочей установки, без будущей миграции.
# Программа таблицы пока не использует (Р2+). Модель — docs/storage-contract-v1.md, «Ответы и решения разбора».
# Пространство — круг людей; на обкатке одна строка «Основное», создаётся вместе с базой.
WORKSPACES_DDL = """CREATE TABLE workspaces (
            workspace_id TEXT PRIMARY KEY,
            name TEXT NOT NULL CHECK(length(name) > 0),
            created_at TEXT NOT NULL) STRICT"""
# Ответ — предложение человека или клиента по месту разбора; только добавлением, без ревизии и без файлов.
# seq — общий порядок записи для ответов и решений (Store._next_review_seq); отказы «нет в пакете» не хранятся.
REVIEW_ANSWERS_DDL = """CREATE TABLE review_answers (
            answer_id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            place_key TEXT NOT NULL CHECK(length(place_key) > 0),
            place_uid TEXT NOT NULL,
            pack_version TEXT NOT NULL,
            card_rev INTEGER NOT NULL CHECK(card_rev >= 1),
            card_fp TEXT NOT NULL,
            seq INTEGER NOT NULL CHECK(seq >= 1),
            payload TEXT NOT NULL,
            note TEXT,
            source TEXT NOT NULL CHECK(length(source) > 0),
            author_user_id TEXT REFERENCES local_users(user_id),
            author_kind TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('submitted', 'rejected')),
            reject_reason TEXT,
            supersedes_answer_id TEXT REFERENCES review_answers(answer_id),
            chooses_answer_ids TEXT,
            confirms_answer_id TEXT REFERENCES review_answers(answer_id),
            show_seq INTEGER,
            operation_id TEXT NOT NULL REFERENCES operations(operation_id),
            created_at TEXT NOT NULL,
            CHECK((state = 'rejected') = (reject_reason IS NOT NULL)),
            UNIQUE(recording_id, seq),
            UNIQUE(operation_id, place_key),
            FOREIGN KEY(recording_id, show_seq) REFERENCES review_events(recording_id, seq)) STRICT"""
REVIEW_ANSWERS_INDEX_DDL = "CREATE INDEX review_answers_by_place ON review_answers(recording_id, place_uid)"
# Решение — что сделано с ответами места при «Применить», отмене, замене, «Не отменять», подтверждении и возврате
# версии. place_key/place_uid пусты у строки restored (возврат версии касается всей записи).
REVIEW_DECISIONS_DDL = """CREATE TABLE review_decisions (
            decision_id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            seq INTEGER NOT NULL CHECK(seq >= 1),
            place_key TEXT,
            place_uid TEXT,
            kind TEXT NOT NULL CHECK(length(kind) > 0),
            answer_ids TEXT NOT NULL,
            outcome TEXT NOT NULL,
            undo_snapshot TEXT,
            operation_id TEXT NOT NULL REFERENCES operations(operation_id),
            result_review_revision INTEGER,
            restored_from_revision INTEGER,
            supersedes_decision_id TEXT REFERENCES review_decisions(decision_id),
            created_at TEXT NOT NULL,
            CHECK((place_key IS NULL) = (place_uid IS NULL)),
            CHECK((place_key IS NULL) = (kind = 'restored')),
            UNIQUE(recording_id, seq),
            FOREIGN KEY(recording_id, result_review_revision)
                REFERENCES review_revisions(recording_id, revision) DEFERRABLE INITIALLY DEFERRED,
            FOREIGN KEY(recording_id, restored_from_revision)
                REFERENCES review_revisions(recording_id, revision) DEFERRABLE INITIALLY DEFERRED) STRICT"""
REVIEW_DECISIONS_INDEX_DDL = "CREATE INDEX review_decisions_by_place ON review_decisions(recording_id, place_uid)"
WORKSPACES_COLUMNS = frozenset(("workspace_id", "name", "created_at"))
REVIEW_ANSWERS_COLUMNS = frozenset((
    "answer_id", "workspace_id", "recording_id", "place_key", "place_uid", "pack_version", "card_rev", "card_fp",
    "seq", "payload", "note", "source", "author_user_id", "author_kind", "state", "reject_reason",
    "supersedes_answer_id", "chooses_answer_ids", "confirms_answer_id", "show_seq", "operation_id", "created_at"))
REVIEW_DECISIONS_COLUMNS = frozenset((
    "decision_id", "workspace_id", "recording_id", "seq", "place_key", "place_uid", "kind", "answer_ids", "outcome",
    "undo_snapshot", "operation_id", "result_review_revision", "restored_from_revision", "supersedes_decision_id",
    "created_at"))
DEFAULT_WORKSPACE_NAME = "Основное"
# Решения, которые не входят в итог снимка (undo.review_pack.decisions): возврат версии касается всей записи.
# Вида attempt нет (план Р, SV-3): пропуски «Применить» не хранятся, причина выводится из строк ответов.
DECISIONS_OUTSIDE_SNAPSHOT = frozenset(("restored",))
# Отказ записи с документом: строки ответов изменились, пока документ готовился (вызывающий может повторить).
REVIEW_ROWS_CHANGED = "review answers changed"
# Строка снятия ответов (payload.kind): при возврате версии снимает ответы, пришедшие после возвращённой ревизии
# (O373-1); снятые ответы и сама строка в исходе места не участвуют (review_answers._place_rows).
WITHDRAW_KIND = "withdraw"
HYPOTHESIS_RUN_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
HYPOTHESIS_SOUND_RE = re.compile(r"^[0-9a-f]{12}$")


class StorageError(Exception):
    pass


class Conflict(StorageError):
    pass


class SnapshotTimeout(Conflict):
    pass


class Refused(ValueError):
    """Отказ, текст которого — для человека (по-русски, без путей и данных): страница и MCP показывают его как есть."""


PARTICIPANT_EMPTY = "Имя участника пустое — введите имя"
PARTICIPANT_EXISTS = "Участник {name} уже есть — выберите его в списке"
PARTICIPANT_UNKNOWN = "Участник не найден — выберите его в списке «Кто отвечает?»"
PARTICIPANT_RESTORED = ("Восстановленная копия базы не активирована: участника добавить нельзя — сначала подключите "
                        "копию в мастере восстановления")


class UnsupportedSchema(StorageError):
    pass


# П2-2: номер схемы совпал, а нужных таблиц или столбцов нет — база создана более ранней сборкой с тем же номером
# (пробные установки). Текст доходит до человека как есть: установщик, rt.py, сервер. Подсказки — только о том,
# что в программе уже есть; штатного пересоздания базы нет.
SCHEMA_PARTS_MISSING = (
    f"База записей не подходит этой версии программы: номер схемы тот же (v{SCHEMA_VERSION}), но в базе нет "
    "части нужных таблиц или столбцов — её создала более ранняя сборка программы. База не изменена. "
    "Что можно сделать: продолжить работу в версии программы, которая создала эту базу; восстановить базу "
    "из резерва, сделанного этой версией программы (rt.py db-restore); или поставить программу заново "
    "в новую папку программы с новой папкой данных.")


# O373-4: снимок разбора прежней формы (ответы внутри снимка, до блока Р) — базу v5 создала сборка до Р2+Р3
# (пробные установки). Переноса старой формы нет (план Р, В-05.12): отказ без записи, тот же совет, что у П2-2.
PRE_BLOCK_R_FIELDS = frozenset(("answers", "conflicts", "rejected", "applications"))
PRE_BLOCK_R_SNAPSHOT = (
    "База записей не подходит этой версии программы: разбор записи в ней хранится в прежнем виде (ответы на "
    "карточки — внутри снимка разбора) — её создала более ранняя сборка программы. База не изменена. "
    "Что можно сделать: продолжить работу в версии программы, которая создала эту базу; восстановить базу "
    "из резерва, сделанного этой версией программы (rt.py db-restore); или поставить программу заново "
    "в новую папку программы с новой папкой данных.")


class Busy(Conflict):
    pass


def _is_busy(exc):
    code = getattr(exc, "sqlite_errorcode", None)
    return ((isinstance(code, int) and (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))
            or "locked" in str(exc).lower() or "busy" in str(exc).lower())


_DRIVE_REMOVABLE, _DRIVE_FIXED = 2, 3


def _drive_type(path):
    """Windows: тип диска пути (GetDriveTypeW: 2 — съёмный, 3 — несъёмный, 4 — сетевой…). Вне Windows — None."""
    if os.name != "nt":
        return None
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(str(Path(path).resolve().anchor))


def check_local_path(path, *, allow_removable=False):
    """Не принимать UNC и диски Windows, не являющиеся локальными fixed-дисками.

    allow_removable=True — ещё и съёмный диск (тип 2): только для назначения резерва (БД-7, решение владельца
    28.11.2026 по вопросу 8). Папка данных, база и корни документов — как прежде, только несъёмный локальный диск."""
    try:
        path = Path(path).absolute()
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("invalid path") from exc
    if os.name == "nt":
        anchor = resolved.anchor
        if anchor.startswith("\\\\") or not anchor:
            raise ValueError("network paths are not supported")
        kind = _drive_type(resolved)
        if kind not in ((_DRIVE_FIXED, _DRIVE_REMOVABLE) if allow_removable else (_DRIVE_FIXED,)):
            raise ValueError("only local fixed drives are supported")
    return path


_NO_HARD_LINKS = (1, 50)         # ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED: том без жёстких ссылок (FAT, exFAT)


def _drop_published_staging(staged, report):
    """Резерв уже опубликован (T264-4): временное имя убрать, а не удалось (файл держит другая программа) — не
    ошибка резерва. Имя остатка — в отчёте (staging_left), сам файл остаётся: его покажет поиск остатков."""
    try:
        staged.unlink()
    except OSError:
        report.setdefault("staging_left", []).append(staged.name)


def _publish_new(staged, destination):
    """Опубликовать проверенный файл под новым именем, не заменяя существующий (БД-7).

    Обычно — жёсткая ссылка (staged остаётся, его удаляет вызывающий). Том без жёстких ссылок (FAT, exFAT, часто
    у внешних дисков) на Windows — переименование: там os.rename не заменяет существующий файл (FileExistsError).
    Вне Windows rename заменяет молча, поэтому там такой том — отказ. -> True, если staged переименован (его больше
    нет), False — опубликована ссылка."""
    try:
        os.link(staged, destination)
        return False
    except FileExistsError:
        raise
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) not in _NO_HARD_LINKS:
            raise
    os.rename(staged, destination)
    return True


_FILE_SHARE_DELETE = 0x4
_HELD_ERRORS = (32, 33)          # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION


class FileHold:
    """Windows: файл открыт этим процессом только на чтение, а другим разрешено лишь переименование (БД-1).

    Пока удержание действует, никто (в том числе SQLite в этом процессе) не откроет файл ни на чтение, ни на запись,
    а переименовать его можно: так базу держат от проверки занятости до публикации восстановленной. Содержимое файла
    не меняется. Вне Windows так проверить и удержать файл нельзя: отказ OSError."""

    def __init__(self, path):
        if os.name != "nt":
            raise OSError("exclusive file hold is supported only on Windows")
        import ctypes
        from ctypes import wintypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateFileW.restype = wintypes.HANDLE
        self._kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        self._kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        # GENERIC_READ, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
        handle = self._kernel32.CreateFileW(str(path), 0x80000000, _FILE_SHARE_DELETE, None, 3, 0x80, None)
        if handle is None or handle == wintypes.HANDLE(-1).value:
            error = ctypes.get_last_error()
            if error in _HELD_ERRORS:
                raise Busy("file is open in another program")
            raise ctypes.WinError(error)
        self._handle = handle

    def close(self):
        if self._handle is not None:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def file_held_elsewhere(path):
    """Windows: открыт ли файл сейчас другой программой (или этим процессом). Файл не меняется: удержание `FileHold`
    берётся и сразу снимается. Иная ошибка открытия — не «занят»: её покажет следующий шаг вызывающего. Вне Windows —
    отказ OSError (так не проверить)."""
    try:
        FileHold(path).close()
    except Busy:
        return True
    except FileNotFoundError:
        return False
    except OSError:
        if os.name != "nt":
            raise
        return False
    return False


def _uuid(value):
    if not isinstance(value, str):
        raise ValueError("expected UUID string")
    try:
        canonical = str(uuid.UUID(value))
    except (ValueError, AttributeError) as exc:
        raise ValueError("invalid UUID") from exc
    if value != canonical:
        raise ValueError("UUID must be canonical")
    return value


check_uuid = _uuid      # для проверки входа вне хранилища (server: submission_id)


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _hash_bytes(value):
    return hashlib.sha256(value).hexdigest()


_FIELD_PREFIX = b"RTZ\x01\x01"
_FIELD_HEADER_SIZE = len(_FIELD_PREFIX) + 8
_FIELD_CHUNK_SIZE = 64 * 1024
MAX_FIELD_BYTES = 256 * 1024**2
MAX_FIELD_BLOB_BYTES = 257 * 1024**2



def pack_field(raw, *, max_raw_size, max_blob_size, level=6):
    """Упаковать байты поля. Предел BLOB включает заголовок."""
    if not isinstance(raw, bytes):
        raise StorageError("expected field bytes")
    if len(raw) > max_raw_size:
        raise StorageError(f"field size {len(raw)} exceeds limit {max_raw_size}")
    try:
        stream = zlib.compress(raw, level)
    except zlib.error as exc:
        raise StorageError("cannot compress field") from exc
    size = _FIELD_HEADER_SIZE + len(stream)
    if size > max_blob_size:
        raise StorageError(f"compressed field size {size} exceeds limit {max_blob_size}")
    return _FIELD_PREFIX + len(raw).to_bytes(8, "big") + stream


def unpack_field(blob, *, max_raw_size, max_blob_size):
    """Прочитать ровно один поток zlib с проверкой размеров и контрольной суммы."""
    if not isinstance(blob, bytes):
        raise StorageError("expected compressed field bytes")
    if len(blob) > max_blob_size:
        raise StorageError(f"compressed field size {len(blob)} exceeds limit {max_blob_size}")
    if len(blob) < _FIELD_HEADER_SIZE or not blob.startswith(_FIELD_PREFIX):
        raise StorageError("unsupported compressed field header")
    raw_size = int.from_bytes(blob[len(_FIELD_PREFIX):_FIELD_HEADER_SIZE], "big")
    if raw_size > max_raw_size:
        raise StorageError(f"field size {raw_size} exceeds limit {max_raw_size}")

    decoder = zlib.decompressobj()
    source = memoryview(blob)
    output = bytearray()
    try:
        for offset in range(_FIELD_HEADER_SIZE, len(blob), _FIELD_CHUNK_SIZE):
            end = min(offset + _FIELD_CHUNK_SIZE, len(blob))
            chunk = source[offset:end]
            while chunk:
                # Один дополнительный байт отличает точный размер от превышения.
                output += decoder.decompress(chunk, min(_FIELD_CHUNK_SIZE, raw_size - len(output) + 1))
                if len(output) > raw_size:
                    raise StorageError("compressed field exceeds declared size")
                if decoder.eof:
                    if decoder.unused_data or end < len(blob):
                        raise StorageError("trailing data after compressed field")
                    break
                chunk = decoder.unconsumed_tail
    except zlib.error as exc:
        raise StorageError("invalid compressed field stream") from exc
    if not decoder.eof or len(output) != raw_size:
        raise StorageError("incomplete compressed field or invalid size")
    return bytes(output)


def _loads(value):
    try:
        return json.loads(value)
    except (TypeError, ValueError) as exc:
        raise StorageError("invalid stored JSON") from exc


def _pack(raw):
    return pack_field(raw, max_raw_size=MAX_FIELD_BYTES, max_blob_size=MAX_FIELD_BLOB_BYTES)


def _unpack(blob):
    return unpack_field(blob, max_raw_size=MAX_FIELD_BYTES, max_blob_size=MAX_FIELD_BLOB_BYTES)


def _bounded_blob(column):
    """Ограничить поле до передачи результата SQLite в Python. Имя задаёт только код запроса."""
    return (f"CASE WHEN typeof({column})='blob' AND length({column})<={MAX_FIELD_BLOB_BYTES} "
            f"THEN {column} END")


def _encode_snapshot(value):
    raw = _json(value).encode("utf-8")
    return _pack(raw), _hash_bytes(raw)


def _encode_revisions(transcript, review):
    text = (*_encode_snapshot(transcript), _json(_transcript_summary(transcript))) if transcript is not None else ()
    places = (*_encode_snapshot(review), _json(_review_summary(review))) if review is not None else ()
    return text, places


def _decode_snapshot(blob, digest):
    raw = _unpack(blob)
    if _hash_bytes(raw) != digest:
        raise StorageError("snapshot hash mismatch")
    value = _loads(raw)
    if not isinstance(value, dict):
        raise StorageError("stored snapshot must be an object")
    return value


def _transcript_summary(payload):
    file = payload.get("file")
    title = payload.get("title")
    recorded_at = payload.get("recorded_at")
    duration = payload.get("duration")
    confirmed = payload.get("names_confirmed")
    return {"summary_version": 1,
            "name": re.split(r"[\\/]", file)[-1] if isinstance(file, str) and file else None,
            "title": title if isinstance(title, str) else None,
            "recorded_at": recorded_at if isinstance(recorded_at, str) else None,
            "duration": duration if type(duration) in (str, int, float) else None,
            "names_confirmed": confirmed if type(confirmed) is bool else None}


def _review_summary(payload):
    # Правила v1 закреплены. Появление нового состояния требует новой версии сводки.
    items = payload.get("review", [])
    if not isinstance(items, list):
        raise StorageError("stored review must be a list")
    open_count = human_count = 0
    for item in items:
        if not isinstance(item, dict):
            raise StorageError("stored review place must be an object")
        status = item.get("status", "open")
        open_count += status == "open"
        human_count += status == "human"
    return {"summary_version": 1, "total": len(items), "open": open_count,
            "unresolved": open_count + human_count}


def read_list_summary(value, kind):
    summary = _loads(value)
    if not isinstance(summary, dict) or type(summary.get("summary_version")) is not int:
        raise StorageError("invalid recording list summary")
    if summary["summary_version"] != 1:
        raise UnsupportedSchema("unsupported recording list summary version")
    if kind == "transcript":
        fields = {"name": str, "title": str, "recorded_at": str,
                  "duration": (str, int, float), "names_confirmed": bool}
        if (summary.keys() != fields.keys() | {"summary_version"} or
                any(summary[key] is not None and not isinstance(summary[key], expected_type)
                    for key, expected_type in fields.items())):
            raise StorageError("invalid transcript summary")
    else:
        if (summary.keys() != {"summary_version", "open", "unresolved", "total"} or
                any(type(summary[key]) is not int for key in ("open", "unresolved", "total")) or
                not 0 <= summary["open"] <= summary["unresolved"] <= summary["total"]):
            raise StorageError("invalid review summary")
    return summary


def _check_list_summary(value, kind, expected):
    summary = read_list_summary(value, kind)
    if _json(summary) != _json(expected):
        raise StorageError("recording list summary mismatch")


def _hash_key(kind):
    """Ключ хэша документа для вида цели реестра файлов."""
    return kind if kind == "archive_manifest" else kind.removeprefix("archive_")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _ref(ref):
    if not isinstance(ref, dict) or set(ref) != {"user_id", "user_name_snapshot"}:
        raise ValueError("invalid author reference")
    ident, name = ref["user_id"], ref["user_name_snapshot"]
    if ident is None:
        if name is not None:
            raise ValueError("unknown author must have null name")
    else:
        _uuid(ident)
        if not isinstance(name, str):
            raise ValueError("known author needs a name snapshot")


def _context(ctx):
    if not isinstance(ctx, dict) or set(ctx) != {
            "actor_kind", "author_ref", "initiated_by", "origin_installation_id"}:
        raise ValueError("invalid actor context")
    if ctx["actor_kind"] not in ACTOR_KINDS:
        raise ValueError("invalid actor kind")
    _ref(ctx["author_ref"])
    _ref(ctx["initiated_by"])
    if ctx["actor_kind"] != "human" and ctx["author_ref"]["user_id"] is not None:
        raise ValueError("automatic action cannot have a human author")
    if ctx["origin_installation_id"] is not None:
        _uuid(ctx["origin_installation_id"])


NAMING_SOURCES = frozenset(("form", "voice", "transcript", "model", "agent", "human"))


def validate_speaker_naming(naming):
    """Поле `speaker_naming`: исходная метка -> {name, source, confirmed, revision[, unknown]}."""
    if not isinstance(naming, dict):
        raise ValueError("speaker_naming must be an object")
    for label, item in naming.items():
        if not isinstance(label, str) or not label or not isinstance(item, dict):
            raise ValueError("invalid speaker_naming entry")
        if not set(item) <= {"name", "source", "confirmed", "revision", "unknown"}:
            raise ValueError("unknown speaker_naming fields")
        if not isinstance(item.get("name"), str) or not item["name"]:
            raise ValueError("speaker_naming name must be text")
        if item.get("source") not in NAMING_SOURCES:
            raise ValueError("invalid speaker_naming source")
        if not isinstance(item.get("confirmed"), bool):
            raise ValueError("speaker_naming confirmed must be boolean")
        if "unknown" in item and not isinstance(item["unknown"], bool):
            raise ValueError("speaker_naming unknown must be boolean")
        rev = item.get("revision")
        if rev is not None and (isinstance(rev, bool) or not isinstance(rev, int) or rev < 0):
            raise ValueError("invalid speaker_naming revision")
    return naming


def _snapshot(value, fields):
    if fields is REVIEW_FIELDS and isinstance(value, dict) and set(value) & PRE_BLOCK_R_FIELDS:
        raise ValueError(PRE_BLOCK_R_SNAPSHOT)
    if not isinstance(value, dict) or not set(value) <= fields:
        raise ValueError("unknown snapshot fields")
    _json(value)
    if fields is TRANSCRIPT_FIELDS:
        if "speaker_naming" in value:
            validate_speaker_naming(value["speaker_naming"])
        segments = value.get("segments", [])
        if not isinstance(segments, list):
            raise ValueError("segments must be a list")
        segment_ids, word_ids = set(), set()
        for segment in segments:
            if not isinstance(segment, dict) or not isinstance(segment.get("segment_id"), str):
                raise ValueError("segment_id required")
            sid = segment["segment_id"]
            if not sid or sid in segment_ids:
                raise ValueError("duplicate or empty segment_id")
            segment_ids.add(sid)
            if "speaker" in segment and segment["speaker"] is not None and not isinstance(segment["speaker"], str):
                raise ValueError("speaker must be text or null")
            for start_key, end_key in (("start", "end"),):
                _validate_times(segment, start_key, end_key)
            words = segment.get("words", [])
            if not isinstance(words, list):
                raise ValueError("words must be a list")
            for word in words:
                if not isinstance(word, dict) or not isinstance(word.get("word_id"), str):
                    raise ValueError("word_id required")
                wid = word["word_id"]
                if not wid or wid in word_ids:
                    raise ValueError("duplicate or empty word_id")
                word_ids.add(wid)
                if "w" in word and not isinstance(word["w"], str):
                    raise ValueError("word text must be text")
                _validate_times(word, "s", "e")
    else:
        items = value.get("review", [])
        if not isinstance(items, list):
            raise ValueError("review must be a list")
        ids = set()
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                raise ValueError("review id required")
            if item["id"] in ids:
                raise ValueError("duplicate review id")
            ids.add(item["id"])


def _validate_times(value, start_key, end_key):
    for key in (start_key, end_key):
        if key in value and (type(value[key]) not in (int, float) or
                             not math.isfinite(value[key]) or value[key] < 0):
            raise ValueError("invalid time")
    if start_key in value and end_key in value and value[start_key] > value[end_key]:
        raise ValueError("time interval reversed")


def _validate_embedded_provenance(value):
    if isinstance(value, dict):
        if "actor_kind" in value:
            kind = value["actor_kind"]
            if kind not in ACTOR_KINDS:
                raise ValueError("invalid actor kind")
            author = value.get("author_ref")
            if author is not None:
                _ref(author)
                if kind != "human" and author["user_id"] is not None:
                    raise ValueError("automatic action cannot have a human author")
        for key, item in value.items():
            if key in ("author_ref", "initiated_by"):
                _ref(item)
            else:
                _validate_embedded_provenance(item)
    elif isinstance(value, list):
        for item in value:
            _validate_embedded_provenance(item)


def validate_pair(transcript, review):
    """Проверить поддерживаемые явные ссылки одного кортежа снимков."""
    _snapshot(transcript, TRANSCRIPT_FIELDS)
    _snapshot(review, REVIEW_FIELDS)
    word_ids = {word["word_id"] for segment in transcript.get("segments", [])
                for word in segment.get("words", [])}
    review_ids = {item["id"] for item in review.get("review", [])}
    for item in review.get("review", []):
        if "word_ids" in item:
            refs = item["word_ids"]
            if (not isinstance(refs, list) or any(not isinstance(x, str) for x in refs)
                    or len(set(refs)) != len(refs) or not set(refs) <= word_ids):
                raise ValueError("review references unknown or duplicate words")
        _validate_times(item, "t1", "t2")
    questions = review.get("questions", [])
    if not isinstance(questions, list):
        raise ValueError("questions must be a list")
    question_ids = set()
    for question in questions:
        if not isinstance(question, dict) or question.get("id") not in review_ids:
            raise ValueError("question references missing review item")
        if question["id"] in question_ids:
            raise ValueError("duplicate question")
        question_ids.add(question["id"])
        refs = question.get("word_ids", [])
        if (not isinstance(refs, list) or any(not isinstance(x, str) for x in refs) or
                len(set(refs)) != len(refs) or not set(refs) <= word_ids):
            raise ValueError("question references unknown or duplicate words")
    version = review.get("question_version")
    if version is not None and not isinstance(version, str):
        raise ValueError("invalid question version")
    _validate_embedded_provenance(transcript)
    _validate_embedded_provenance(review)


def _connect_live_readonly(path):
    """Соединение только для чтения живой базы (БД-2, S-1): всегда обычное mode=ro, запись запрещена и в самом
    соединении (`PRAGMA query_only=ON` до первого запроса; касается и validate_copy(live=True)).

    Живую базу в любой момент может начать писать другой процесс (сервер, экран, обработка). Режим immutable=1
    обещает SQLite, что файл не меняется, поэтому такой читатель после чужой записи видит прежнее состояние, а
    соседний запрос может получить «database disk image is malformed» (опыты А и Б, 28.11.2026). mode=ro видит
    всё подтверждённое.

    Читатель mode=ro никогда не переносит журнал в основной файл: ни журнал после сбоя (требование №215), ни
    журнал работающего писателя. Основной файл и -wal он не меняет при любом порядке открытия и закрытия
    (T275-1, T275-2: выбор режима по размеру -wal давал гонку, а читатель на запись, закрываясь последним,
    переписывал основной файл). Чтобы подтверждённое не оставалось только в -wal, пока читатель открыт (S267-1),
    журнал переносит писатель при закрытии (Store.close). Цена: на закрытой базе читатель отмечается в -shm и
    создаёт -wal (0 байт) и -shm и убрать их не может; их убирает следующее закрытие соединения на запись. Для
    чтения нужно право создать -shm в папке базы (у папки данных программы оно есть)."""
    db = _connect(check_local_path(path).resolve(), "ro")
    try:
        db.execute("PRAGMA query_only=ON")
    except BaseException:
        db.close()
        raise
    return db


def _connect_snapshot_readonly(path):
    """Соединение только для чтения файла, который никто не пишет: подготовленная этим вызовом копия
    (`.incomplete-*`) или опубликованный резерв. Живую базу так не открывать (см. _connect_live_readonly).

    Если рядом нет ни -wal, ни -shm, все записи уже в основном файле: открываем с immutable=1, и рядом ничего не
    появляется. Если они есть, данные могут лежать в -wal, а immutable=1 его игнорирует, поэтому обычное mode=ro
    (меняется или создаётся только -shm; основной файл и -wal не меняются)."""
    resolved = check_local_path(path).resolve()
    busy = any(Path(str(resolved) + suffix).exists() for suffix in ("-wal", "-shm"))
    return _connect(resolved, "ro" if busy else "ro&immutable=1")


def _connect(path, mode):
    uri = check_local_path(path).resolve().as_uri() + "?mode=" + mode
    try:
        db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    except sqlite3.OperationalError as exc:
        if _is_busy(exc):
            raise Busy("database is busy") from exc
        raise StorageError("cannot open database") from exc
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
    except sqlite3.DatabaseError as exc:
        db.close()
        if _is_busy(exc):
            raise Busy("database is busy") from exc
        raise UnsupportedSchema("invalid or unsupported database") from exc
    return db


def _initialize_at(path, initial_display_name=None):
    """Явно создать новую пустую БД; существующий файл не заменяется."""
    if initial_display_name is not None and not isinstance(initial_display_name, str):
        raise ValueError("display name must be text")
    path = Path(path)
    with path.open("xb"):
        pass
    db = _connect(path, "rw")
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE store_meta (store_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL);
        CREATE TABLE local_users (user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE installations (installation_id TEXT PRIMARY KEY,
            current_user_id TEXT NOT NULL REFERENCES local_users(user_id),
            active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)));
        CREATE TABLE recordings (recording_id TEXT PRIMARY KEY, location TEXT NOT NULL,
            audio_root_id TEXT REFERENCES audio_places(place_id), audio_relative TEXT,
            source_revision INTEGER NOT NULL, review_revision INTEGER NOT NULL,
            CHECK((audio_root_id IS NULL) = (audio_relative IS NULL)),
            FOREIGN KEY(recording_id, source_revision)
                REFERENCES transcript_revisions(recording_id, revision) DEFERRABLE INITIALLY DEFERRED,
            FOREIGN KEY(recording_id, review_revision)
                REFERENCES review_revisions(recording_id, revision) DEFERRABLE INITIALLY DEFERRED);
        CREATE TABLE operations (operation_id TEXT PRIMARY KEY, kind TEXT NOT NULL,
            parameters_hash TEXT NOT NULL, context_json TEXT NOT NULL, result_json TEXT NOT NULL,
            author_user_id TEXT REFERENCES local_users(user_id),
            initiator_user_id TEXT REFERENCES local_users(user_id),
            installation_id TEXT REFERENCES installations(installation_id), created_at TEXT NOT NULL);
        CREATE TABLE transcript_revisions (recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            revision INTEGER NOT NULL, parent_revision INTEGER, payload BLOB NOT NULL,
            payload_hash TEXT NOT NULL, list_summary TEXT NOT NULL, operation_id TEXT NOT NULL REFERENCES operations(operation_id),
            restored_from INTEGER,
            PRIMARY KEY(recording_id, revision),
            FOREIGN KEY(recording_id, parent_revision) REFERENCES transcript_revisions(recording_id, revision),
            FOREIGN KEY(recording_id, restored_from) REFERENCES transcript_revisions(recording_id, revision));
        CREATE TABLE review_revisions (recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            revision INTEGER NOT NULL, parent_revision INTEGER, source_revision INTEGER NOT NULL,
            payload BLOB NOT NULL, payload_hash TEXT NOT NULL, list_summary TEXT NOT NULL,
            operation_id TEXT NOT NULL REFERENCES operations(operation_id),
            restored_from INTEGER,
            PRIMARY KEY(recording_id, revision),
            FOREIGN KEY(recording_id, parent_revision) REFERENCES review_revisions(recording_id, revision),
            FOREIGN KEY(recording_id, source_revision) REFERENCES transcript_revisions(recording_id, revision),
            FOREIGN KEY(recording_id, restored_from) REFERENCES review_revisions(recording_id, revision));
        CREATE TABLE document_versions (
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            document_revision INTEGER NOT NULL,
            source_revision INTEGER NOT NULL,
            review_revision INTEGER NOT NULL,
            md BLOB NOT NULL, json BLOB NOT NULL, manifest BLOB NOT NULL, archive_manifest BLOB NOT NULL,
            hashes TEXT NOT NULL, operation_id TEXT NOT NULL REFERENCES operations(operation_id),
            PRIMARY KEY(recording_id, document_revision),
            FOREIGN KEY(recording_id, source_revision) REFERENCES transcript_revisions(recording_id, revision),
            FOREIGN KEY(recording_id, review_revision) REFERENCES review_revisions(recording_id, revision));
        CREATE TABLE audio_places (
            place_id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, path_spelling TEXT NOT NULL);
        CREATE TABLE allowed_roots (
            root_id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, path_spelling TEXT NOT NULL,
            requires_remap INTEGER NOT NULL DEFAULT 0 CHECK(requires_remap IN (0,1)),
            role TEXT NOT NULL DEFAULT 'documents', audio_place_id TEXT REFERENCES audio_places(place_id),
            place_relative TEXT, CHECK((audio_place_id IS NULL) = (place_relative IS NULL)));
        CREATE TABLE restore_guard (id INTEGER PRIMARY KEY CHECK(id=1),
            locked INTEGER NOT NULL CHECK(locked IN (0,1)));
        INSERT INTO restore_guard VALUES (1, 0);
        CREATE TABLE document_outbox (
            recording_id TEXT NOT NULL, document_revision INTEGER NOT NULL,
            root_id TEXT NOT NULL REFERENCES allowed_roots(root_id),
            state TEXT NOT NULL CHECK(state IN ('pending', 'writing', 'synced', 'conflict', 'error')),
            generation INTEGER NOT NULL, expected_previous_hashes TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, error_code TEXT,
            PRIMARY KEY(recording_id, document_revision),
            FOREIGN KEY(recording_id, document_revision)
                REFERENCES document_versions(recording_id, document_revision));
        CREATE TABLE file_locations (
            root_id TEXT NOT NULL REFERENCES allowed_roots(root_id), relative_path TEXT NOT NULL,
            canonical_path TEXT NOT NULL UNIQUE,
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id), kind TEXT NOT NULL,
            confirmed_revision INTEGER, confirmed_hash TEXT, generation INTEGER NOT NULL DEFAULT 0,
            conflict INTEGER NOT NULL DEFAULT 0 CHECK(conflict IN (0,1)),
            PRIMARY KEY(root_id, relative_path));
        CREATE TABLE document_conflicts (
            conflict_id TEXT PRIMARY KEY, recording_id TEXT NOT NULL, document_revision INTEGER NOT NULL,
            kind TEXT NOT NULL, relative_path TEXT NOT NULL, observed_bytes BLOB,
            observed_hash TEXT NOT NULL, observed_size INTEGER NOT NULL,
            resolution_operation_id TEXT REFERENCES operations(operation_id),
            FOREIGN KEY(recording_id, document_revision)
                REFERENCES document_outbox(recording_id, document_revision));
        CREATE TABLE materialization_events (
            event_id TEXT PRIMARY KEY, recording_id TEXT NOT NULL, document_revision INTEGER NOT NULL,
            kind TEXT NOT NULL, event_type TEXT NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(recording_id, document_revision)
                REFERENCES document_outbox(recording_id, document_revision));
        CREATE TABLE conspects (
            conspect_id TEXT PRIMARY KEY, recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            name TEXT NOT NULL, root_id TEXT NOT NULL REFERENCES allowed_roots(root_id),
            json_relative TEXT NOT NULL, md_relative TEXT NOT NULL, current_revision INTEGER NOT NULL,
            UNIQUE(recording_id, name),
            FOREIGN KEY(conspect_id, current_revision)
                REFERENCES conspect_revisions(conspect_id, revision) DEFERRABLE INITIALLY DEFERRED);
        CREATE TABLE conspect_revisions (
            conspect_id TEXT NOT NULL REFERENCES conspects(conspect_id),
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            revision INTEGER NOT NULL, parent_revision INTEGER, source_revision INTEGER NOT NULL,
            payload BLOB NOT NULL, payload_hash TEXT NOT NULL, json BLOB NOT NULL, md BLOB NOT NULL,
            json_hash TEXT NOT NULL, md_hash TEXT NOT NULL,
            operation_id TEXT NOT NULL REFERENCES operations(operation_id),
            context_json TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(conspect_id, revision),
            FOREIGN KEY(conspect_id, parent_revision) REFERENCES conspect_revisions(conspect_id, revision),
            FOREIGN KEY(conspect_id) REFERENCES conspects(conspect_id),
            FOREIGN KEY(recording_id, source_revision)
                REFERENCES transcript_revisions(recording_id, revision));
        CREATE TABLE conspect_outbox (
            conspect_id TEXT NOT NULL, revision INTEGER NOT NULL,
            root_id TEXT NOT NULL REFERENCES allowed_roots(root_id),
            state TEXT NOT NULL CHECK(state IN ('pending','writing','synced','conflict','error')),
            expected_previous_hashes TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            error_code TEXT, PRIMARY KEY(conspect_id, revision),
            FOREIGN KEY(conspect_id, revision) REFERENCES conspect_revisions(conspect_id, revision));
        CREATE TABLE conspect_file_locations (
            root_id TEXT NOT NULL REFERENCES allowed_roots(root_id), relative_path TEXT NOT NULL,
            canonical_path TEXT NOT NULL UNIQUE,
            conspect_id TEXT NOT NULL REFERENCES conspects(conspect_id), kind TEXT NOT NULL,
            confirmed_revision INTEGER, confirmed_hash TEXT, generation INTEGER NOT NULL DEFAULT 0,
            conflict INTEGER NOT NULL DEFAULT 0 CHECK(conflict IN (0,1)),
            PRIMARY KEY(root_id, relative_path));
        CREATE TABLE conspect_conflicts (
            conflict_id TEXT PRIMARY KEY, conspect_id TEXT NOT NULL, revision INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('json','md')), relative_path TEXT NOT NULL,
            observed_bytes BLOB, observed_hash TEXT NOT NULL, observed_size INTEGER NOT NULL,
            resolution_operation_id TEXT REFERENCES operations(operation_id),
            FOREIGN KEY(conspect_id, revision) REFERENCES conspect_outbox(conspect_id, revision));
        CREATE TABLE workflow_requests (
            request_id TEXT PRIMARY KEY, source TEXT NOT NULL, policy_json TEXT NOT NULL,
            context_json TEXT NOT NULL, state TEXT NOT NULL, job_id TEXT UNIQUE,
            recording_id TEXT REFERENCES recordings(recording_id), model_task_json TEXT,
            model_result_json TEXT, model_attempts INTEGER NOT NULL DEFAULT 0,
            policy_revision INTEGER NOT NULL DEFAULT 1, model_run_id TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE workflow_policy_versions (
            request_id TEXT NOT NULL REFERENCES workflow_requests(request_id),
            revision INTEGER NOT NULL, policy_json TEXT NOT NULL, context_json TEXT NOT NULL,
            created_at TEXT NOT NULL, PRIMARY KEY(request_id, revision));
        CREATE TABLE workflow_assessments (
            request_id TEXT NOT NULL REFERENCES workflow_requests(request_id), assessment_hash TEXT NOT NULL,
            payload_json TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(request_id, assessment_hash));
        CREATE TABLE workflow_verifications (
            verification_id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES workflow_requests(request_id),
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id), source_revision INTEGER NOT NULL,
            review_revision INTEGER NOT NULL, context_json TEXT NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(recording_id, source_revision) REFERENCES transcript_revisions(recording_id, revision),
            FOREIGN KEY(recording_id, review_revision) REFERENCES review_revisions(recording_id, revision));
        CREATE TABLE workflow_model_parts (
            request_id TEXT NOT NULL REFERENCES workflow_requests(request_id),
            task_hash TEXT NOT NULL, part_index INTEGER NOT NULL, result_json TEXT NOT NULL,
            created_at TEXT NOT NULL, PRIMARY KEY(request_id, task_hash, part_index));
        CREATE TABLE workflow_question_slots (
            request_id TEXT NOT NULL REFERENCES workflow_requests(request_id), slot INTEGER NOT NULL,
            question_id TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(request_id, slot), UNIQUE(request_id, question_id));
        CREATE TABLE workflow_runs (
            run_id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES workflow_requests(request_id),
            kind TEXT NOT NULL, state TEXT NOT NULL, executor TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE workflow_steps (
            step_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
            kind TEXT NOT NULL, state TEXT NOT NULL, result_json TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(run_id, kind));
        """ + REVIEW_EVENTS_DDL + ";\n" + HYPOTHESES_DDL + ";\n" + HYPOTHESES_INDEX_DDL + ";\n"
            + CLOUD_DECISIONS_DDL + ";\n" + WORKSPACES_DDL + ";\n" + REVIEW_ANSWERS_DDL + ";\n"
            + REVIEW_ANSWERS_INDEX_DDL + ";\n" + REVIEW_DECISIONS_DDL + ";\n" + REVIEW_DECISIONS_INDEX_DDL + ";")
        db.execute("INSERT INTO store_meta VALUES (?, ?)", (str(uuid.uuid4()), SCHEMA_VERSION))
        db.execute("INSERT INTO workspaces VALUES (?, ?, ?)", (str(uuid.uuid4()), DEFAULT_WORKSPACE_NAME, _now()))
        if initial_display_name is not None:
            user_id, installation_id = str(uuid.uuid4()), str(uuid.uuid4())
            now = _now()
            db.execute("INSERT INTO local_users VALUES (?, ?, ?, ?)",
                       (user_id, initial_display_name, now, now))
            db.execute("INSERT INTO installations VALUES (?, ?, 1)", (installation_id, user_id))
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()
    return open_store(path)


def initialize(path, *, initial_display_name=None):
    """Подготовить новую БД отдельно и опубликовать без замены существующего файла.

    Если передано initial_display_name, локальный пользователь и установка
    создаются в той же транзакции, что и схема.
    """
    if initial_display_name is not None and not isinstance(initial_display_name, str):
        raise ValueError("display name must be text")
    path = check_local_path(path)
    if path.exists():
        raise FileExistsError(path)
    staged = path.with_name(path.name + ".incomplete-" + uuid.uuid4().hex)
    try:
        created = _initialize_at(staged, initial_display_name)
        created.close()
        validate_copy(staged, live=False)       # своя неопубликованная копия: чтение снимка (БД-2)
        _release_wal_files(staged)
        os.link(staged, path)
    except BaseException:
        _remove_unpublished(staged)       # свой незаконченный файл; каждый повтор иначе оставлял бы ещё один
        raise
    left = {}
    _drop_published_staging(staged, left)      # Б29-1: база уже опубликована и проверена; имя не удалилось — не отказ
    if left:
        try:
            print("[storage] база создана, но временное имя не удалилось (его держит другая программа): это второе имя "
                  "той же базы, не открывайте его, удалите после закрытия программы", file=sys.stderr)
        except (OSError, ValueError, UnicodeError):
            pass                              # предупреждение необязательно: база уже опубликована
    return open_store(path)


def _release_wal_files(path):
    """Убрать служебные -wal/-shm временного имени до публикации файла.

    validate_copy копии обычно не оставляет служебных файлов (см. _connect_snapshot_readonly), но страхуемся:
    если они уже были, соединение только для чтения не может их удалить, и они остались бы
    рядом под временным именем. Последнее закрываемое соединение для записи само переносит
    журнал в файл и удаляет их; журнал SQLite открывает только при первом обращении к базе,
    поэтому нужно одно чтение.
    """
    db = _connect(path, "rw")
    try:
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
    finally:
        db.close()


def _stage(on_stage, name):
    """Сообщить этап резерва; сбой наблюдателя резерв не прерывает."""
    if on_stage is not None:
        try:
            on_stage(name)
        except Exception:
            pass


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remove_unpublished(staged):
    """Удалить неопубликованный временный файл (резерва или новой базы) и его служебные -wal/-shm/-journal.

    Только имена этого вызова (`<назначение>.incomplete-<uuid>`). Ошибка удаления (файл держит другая программа)
    не заменяет исходную ошибку: файл тогда остаётся и готовым резервом или базой не считается.
    """
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            staged.with_name(staged.name + suffix).unlink(missing_ok=True)
        except OSError:
            pass


def _check_schema(db):
    required = {"store_meta", "local_users", "installations", "recordings", "operations",
                "transcript_revisions", "review_revisions", "document_versions", "allowed_roots",
                "restore_guard", "document_outbox", "document_conflicts", "file_locations",
                "materialization_events", "conspects", "conspect_revisions", "conspect_outbox",
                "conspect_file_locations", "conspect_conflicts", "workflow_requests",
                "workflow_runs", "workflow_steps", "workflow_policy_versions", "workflow_assessments",
                "workflow_verifications", "workflow_model_parts", "workflow_question_slots",
                "review_events", "hypotheses", "cloud_decisions", "workspaces", "review_answers",
                "review_decisions"}
    try:
        rows = db.execute("SELECT schema_version FROM store_meta").fetchall()
        if len(rows) != 1 or rows[0][0] != SCHEMA_VERSION:
            raise UnsupportedSchema(f"Несовместимая схема базы записей. Требуется схема v{SCHEMA_VERSION}.")
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required <= names:
            raise UnsupportedSchema(SCHEMA_PARTS_MISSING)
        columns = {
            "store_meta": {"store_id", "schema_version"},
            "recordings": {"recording_id", "location", "audio_root_id", "audio_relative", "source_revision", "review_revision"},
            "audio_places": {"place_id", "path", "path_spelling"},
            "allowed_roots": {"root_id", "path", "path_spelling", "requires_remap", "role",
                              "audio_place_id", "place_relative"},
            "operations": {"operation_id", "context_json", "parameters_hash", "result_json"},
            "transcript_revisions": {"recording_id", "revision", "payload", "payload_hash", "list_summary"},
            "review_revisions": {"recording_id", "revision", "source_revision", "payload", "payload_hash", "list_summary"},
            "document_versions": {"recording_id", "document_revision", "source_revision", "review_revision",
                                  "md", "json", "manifest", "archive_manifest", "hashes"},
            "document_outbox": {"recording_id", "document_revision", "root_id", "state",
                                "generation", "expected_previous_hashes"},
            "file_locations": {"root_id", "relative_path", "canonical_path", "confirmed_revision",
                               "confirmed_hash", "generation", "conflict"},
            "conspects": {"conspect_id", "recording_id", "name", "root_id", "json_relative",
                          "md_relative", "current_revision"},
            "conspect_revisions": {"conspect_id", "recording_id", "revision", "parent_revision", "source_revision",
                                   "payload", "payload_hash", "json", "md", "json_hash", "md_hash"},
            "conspect_outbox": {"conspect_id", "revision", "root_id", "state",
                                "expected_previous_hashes", "attempts"},
            "conspect_file_locations": {"root_id", "relative_path", "canonical_path", "conspect_id",
                                        "kind", "confirmed_revision", "confirmed_hash", "generation", "conflict"},
            "conspect_conflicts": {"conflict_id", "conspect_id", "revision", "kind", "relative_path",
                                   "observed_bytes", "observed_hash", "observed_size", "resolution_operation_id"},
            "workflow_requests": {"request_id", "source", "policy_json", "context_json", "state",
                                  "job_id", "recording_id", "model_task_json", "model_result_json",
                                  "model_attempts", "policy_revision", "model_run_id", "created_at", "updated_at"},
            "workflow_policy_versions": {"request_id", "revision", "policy_json", "context_json", "created_at"},
            "workflow_assessments": {"request_id", "assessment_hash", "payload_json", "created_at"},
            "workflow_verifications": {"verification_id", "request_id", "recording_id", "source_revision",
                                       "review_revision", "context_json", "created_at"},
            "workflow_model_parts": {"request_id", "task_hash", "part_index", "result_json", "created_at"},
            "workflow_question_slots": {"request_id", "slot", "question_id", "created_at"},
            "workflow_runs": {"run_id", "request_id", "kind", "state", "executor", "created_at", "updated_at"},
            "workflow_steps": {"step_id", "run_id", "kind", "state", "result_json", "created_at", "updated_at"},
        }
        columns.update(review_events=REVIEW_EVENTS_COLUMNS, hypotheses=HYPOTHESES_COLUMNS,
                       cloud_decisions=CLOUD_DECISIONS_COLUMNS, workspaces=WORKSPACES_COLUMNS,
                       review_answers=REVIEW_ANSWERS_COLUMNS, review_decisions=REVIEW_DECISIONS_COLUMNS)
        blob_columns = {
            "transcript_revisions": ("payload",),
            "review_revisions": ("payload",),
            "document_versions": DOCUMENT_BLOB_FIELDS,
            "conspect_revisions": ("payload", "json", "md"),
        }
        for table, expected in columns.items():
            declared = {row[1]: row[2].upper() for row in db.execute(f"PRAGMA table_info({table})")}
            if not expected <= declared.keys():
                raise UnsupportedSchema(SCHEMA_PARTS_MISSING)
            if any(declared.get(field) != "BLOB" for field in blob_columns.get(table, ())):
                raise UnsupportedSchema("unsupported field type")
    except sqlite3.DatabaseError as exc:
        if _is_busy(exc):
            raise Busy("database is busy") from exc
        raise UnsupportedSchema("invalid or unsupported database") from exc


def open_store(path):
    """Открыть существующую совместимую БД, не создавать и не мигрировать."""
    db = _connect(path, "rw")
    try:
        _check_schema(db)
        db.execute("PRAGMA synchronous=FULL")
        return Store(db)
    except BaseException:
        db.close()
        raise


def open_store_readonly(path, *, snapshot=False):
    """Открыть совместимую БД только для чтения (query_only).

    По умолчанию — живая база (без immutable, запись запрещена): видит всё подтверждённое, в том числе записанное
    другим процессом после открытия; основной файл и -wal не меняет, на закрытой базе оставляет пустой -wal и -shm
    до следующего закрытия соединения на запись (см. _connect_live_readonly). snapshot=True — файл, который никто не
    пишет (резерв, своя неопубликованная копия): без служебных файлов рядом — неизменяемым, следов не оставляет
    (см. _connect_snapshot_readonly); обычно через open_snapshot_readonly."""
    return _readonly_store(_connect_snapshot_readonly(path) if snapshot else _connect_live_readonly(path))


def open_snapshot_readonly(path):
    """Открыть только для чтения файл базы, который никто не пишет (резерв, своя неопубликованная копия): без
    служебных файлов рядом — неизменяемым, следов не оставляет. Для живой базы — open_store_readonly.
    Вызывает open_store_readonly(snapshot=True): у чтения базы одна точка входа (ею пользуются и проверки
    лаборатории, которые следят за штатным чтением источника)."""
    return open_store_readonly(path, snapshot=True)


def open_immutable_snapshot(path):
    """Открыть базу только неизменяемой (immutable=1), что бы ни лежало рядом: ни -wal, ни -shm не создаются, не
    меняются и не переносятся, основной файл не меняется. Для источника, который нельзя трогать даже служебными
    файлами (копия базы в песочницу Лаборатории): open_snapshot_readonly при -wal/-shm рядом открывает обычным
    mode=ro, а оно меняет или создаёт -shm.

    Цена: содержимое -wal не читается. У возвращённого Store признак journal_ignored — True, если непустой -wal
    был рядом до открытия или после проверки схемы: тогда подтверждённое в журнале не учтено, и чтение могло быть
    несогласованным (вызывающий проверяет копию или берёт другой путь). Схема проверяется штатно; запись запрещена
    (query_only)."""
    resolved = check_local_path(path).resolve()
    wal = Path(str(resolved) + "-wal")

    def journal():
        try:
            return wal.stat().st_size > 0
        except FileNotFoundError:
            return False
    before = journal()
    store = _readonly_store(_connect(resolved, "ro&immutable=1"))
    store.journal_ignored = before or journal()
    return store


def _readonly_store(db):
    try:
        _check_schema(db)
        db.execute("PRAGMA query_only=ON")
        return Store(db)
    except BaseException:
        db.close()
        raise


def damaged_conflict_copies(db):
    """Копии правок, у которых не совпал размер или сумма. Отсутствие копии (файл больше предела) — не повреждение."""
    found = []
    for scope, table in (("document", "document_conflicts"), ("conspect", "conspect_conflicts")):
        for row in db.execute("SELECT conflict_id, relative_path, observed_bytes, observed_hash, observed_size "
                              f"FROM {table} ORDER BY rowid"):
            content = row["observed_bytes"]
            if content is not None and (len(content) != row["observed_size"] or
                                        _hash_bytes(content) != row["observed_hash"]):
                found.append({"scope": scope, "conflict_id": row["conflict_id"],
                              "relative_path": row["relative_path"]})
    return found


def _id_list(value, *, allow_empty=True):
    """JSON-список кодов (строк UUID) без повторов; иначе ValueError."""
    if not isinstance(value, list) or (not value and not allow_empty) or len(set(value)) != len(value):
        raise ValueError("expected list of ids")
    for item in value:
        _uuid(item)
    return value


def _text(value, field):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be non-empty text")


def _revision_number(value, field):
    if value is not None and (type(value) is not int or value < 1):
        raise ValueError(f"{field} must be a positive integer")


_ANSWER_REQUIRED = frozenset(("place_key", "place_uid", "pack_version", "card_rev", "card_fp", "payload", "source"))
_ANSWER_OPTIONAL = frozenset(("note", "state", "reject_reason", "supersedes_answer_id", "chooses_answer_ids",
                              "confirms_answer_id", "show_seq"))


def _answer_row(item):
    """Поля одной строки ответа от вызывающего (без кода, seq, автора, операции и времени — их ставит Store)."""
    if not isinstance(item, dict) or not _ANSWER_REQUIRED <= set(item) <= _ANSWER_REQUIRED | _ANSWER_OPTIONAL:
        raise ValueError("invalid review answer fields")
    row = {key: item.get(key) for key in _ANSWER_REQUIRED | _ANSWER_OPTIONAL}
    row["state"] = row["state"] if row["state"] is not None else "submitted"
    for field in ("place_key", "pack_version", "card_fp", "source"):
        _text(row[field], field)
    _uuid(row["place_uid"])
    if type(row["card_rev"]) is not int or row["card_rev"] < 1:
        raise ValueError("card_rev must be a positive integer")
    if not isinstance(row["payload"], dict):
        raise ValueError("payload must be an object")
    if row["note"] is not None and not isinstance(row["note"], str):
        raise ValueError("note must be text")
    if row["state"] not in ("submitted", "rejected"):
        raise ValueError("invalid answer state")
    if row["state"] == "rejected":
        _text(row["reject_reason"], "reject_reason")
    elif row["reject_reason"] is not None:
        raise ValueError("reject_reason only for rejected answers")
    for field in ("supersedes_answer_id", "confirms_answer_id"):
        if row[field] is not None:
            _uuid(row[field])
    if row["chooses_answer_ids"] is not None:
        _id_list(row["chooses_answer_ids"], allow_empty=False)
    _revision_number(row["show_seq"], "show_seq")
    return row


_DECISION_REQUIRED = frozenset(("kind", "answer_ids", "outcome"))
_DECISION_OPTIONAL = frozenset(("place_key", "place_uid", "undo_snapshot", "result_review_revision",
                                "restored_from_revision", "supersedes_decision_id"))


def _decision_row(item):
    """Поля одной строки решения от вызывающего (без кода, seq, пространства, операции и времени)."""
    if not isinstance(item, dict) or not _DECISION_REQUIRED <= set(item) <= _DECISION_REQUIRED | _DECISION_OPTIONAL:
        raise ValueError("invalid review decision fields")
    row = {key: item.get(key) for key in _DECISION_REQUIRED | _DECISION_OPTIONAL}
    _text(row["kind"], "kind")
    if (row["place_key"] is None) != (row["place_uid"] is None):
        raise ValueError("place_key and place_uid go together")
    if row["place_key"] is not None:
        _text(row["place_key"], "place_key")
        _uuid(row["place_uid"])
    _id_list(row["answer_ids"])
    if not isinstance(row["outcome"], dict):
        raise ValueError("outcome must be an object")
    _revision_number(row["result_review_revision"], "result_review_revision")
    _revision_number(row["restored_from_revision"], "restored_from_revision")
    if row["supersedes_decision_id"] is not None:
        _uuid(row["supersedes_decision_id"])
    if not _restored_rule(row["kind"], row["place_uid"], row["answer_ids"], row["result_review_revision"],
                          row["restored_from_revision"]):
        raise ValueError("only restored decision is without place; it has no answers and both revisions")
    return row


def _decision_batch(decisions):
    """Строки решений одной записи (план Р, SV-5): у каждой заданный вызывающим decision_id (черновик выделил его
    заранее и вписал в итог снимка). -> список копий; None — пусто."""
    if decisions is None:
        return []
    if not isinstance(decisions, list):
        raise ValueError("decisions must be a list")
    out = []
    for item in decisions:
        if not isinstance(item, dict):
            raise ValueError("invalid review decision fields")
        _uuid(item.get("decision_id"))
        if "result_review_revision" in item or item.get("kind") == "restored":
            raise ValueError("decision revision and restored rows are set by storage")
        _decision_row({key: value for key, value in item.items() if key != "decision_id"})
        out.append(copy.deepcopy(item))
    if len({item["decision_id"] for item in out}) != len(out):
        raise ValueError("duplicate decision id")
    return out


def restored_decision(operation_id, result_revision, restored_from_revision):
    """Строка возврата версии (TR-10): одна на операцию возврата, код выводится из кода операции — документ строит
    её до вставки, commit_change вставляет ту же."""
    return {"decision_id": str(uuid.uuid5(uuid.UUID(operation_id), "restored")), "kind": "restored",
            "answer_ids": [], "outcome": {}, "result_review_revision": result_revision,
            "restored_from_revision": restored_from_revision}


def _restored_rule(kind, place_uid, answer_ids, result_revision, restored_from):
    """Без места — только строка restored (возврат версии касается всей записи); у неё нет ответов и указаны обе
    ревизии. Остальные решения — всегда у места."""
    if kind != "restored":
        return place_uid is not None
    return place_uid is None and not answer_ids and result_revision is not None and restored_from is not None


def _check_review_rows(db, checker):
    """Ответы, решения и итог в снимках разбора (блок Р, TR-10). Внешние ключи SQLite ссылки внутри JSON не проверяют,
    поэтому они сверяются здесь: каждая ссылка есть, той же записи и того же места (place_uid) и раньше по общему seq
    записи; итог снимка ссылается на решения той же записи, а в силе — последнее решение места из списка."""
    if db.execute("SELECT count(*) FROM workspaces").fetchone()[0] < 1:
        raise StorageError("workspace missing")
    answers = {row["answer_id"]: row for row in db.execute("SELECT * FROM review_answers")}
    decisions = {row["decision_id"]: row for row in db.execute("SELECT * FROM review_decisions")}

    def linked(target, row, error):
        if (target is None or target["recording_id"] != row["recording_id"] or
                target["place_uid"] != row["place_uid"] or target["seq"] >= row["seq"]):
            raise StorageError(error)

    seqs = {}
    for row in [*answers.values(), *decisions.values()]:
        key = (row["recording_id"], row["seq"])
        if key in seqs:
            raise StorageError("review seq collision")
        seqs[key] = row
    for row in answers.values():
        try:
            _uuid(row["answer_id"])
            _uuid(row["place_uid"])
            if not isinstance(_loads(row["payload"]), dict):
                raise ValueError("payload must be an object")
            chosen = (None if row["chooses_answer_ids"] is None else
                      _id_list(_loads(row["chooses_answer_ids"]), allow_empty=False))
            payload = _loads(row["payload"])
            withdrawn = (_id_list(payload.get("answer_ids"), allow_empty=False)
                         if payload.get("kind") == WITHDRAW_KIND else ())
        except (ValueError, TypeError, StorageError) as exc:
            raise StorageError("review answer is malformed") from exc
        if row["author_kind"] not in ACTOR_KINDS or (
                row["author_kind"] != "human" and row["author_user_id"] is not None):
            raise StorageError("review answer author mismatch")
        for ident in [row["supersedes_answer_id"], row["confirms_answer_id"], *(chosen or ()), *withdrawn]:
            if ident is not None:
                linked(answers.get(ident), row, "review answer reference mismatch")
    for row in decisions.values():
        try:
            _uuid(row["decision_id"])
            if row["place_uid"] is not None:
                _uuid(row["place_uid"])
            answer_ids = _id_list(_loads(row["answer_ids"]))
            if not isinstance(_loads(row["outcome"]), dict):
                raise ValueError("outcome must be an object")
            if row["undo_snapshot"] is not None:
                _loads(row["undo_snapshot"])
        except (ValueError, TypeError, StorageError) as exc:
            raise StorageError("review decision is malformed") from exc
        if not _restored_rule(row["kind"], row["place_uid"], answer_ids, row["result_review_revision"],
                              row["restored_from_revision"]):
            raise StorageError("restored decision mismatch")
        for ident in answer_ids:
            linked(answers.get(ident), row, "review decision reference mismatch")
        if row["supersedes_decision_id"] is not None:
            linked(decisions.get(row["supersedes_decision_id"]), row, "review decision reference mismatch")
    for item in db.execute("SELECT recording_id, revision FROM review_revisions"):
        payload = checker.get_revision(item["recording_id"], "review", item["revision"])["payload"]
        pack = (payload.get("undo") or {}).get("review_pack") or {}
        if "decisions" not in pack and "in_force" not in pack:
            continue
        try:
            listed = _id_list(pack.get("decisions", []))
            in_force = pack.get("in_force", {})
            if not isinstance(in_force, dict):
                raise ValueError("in_force must be an object")
        except (ValueError, TypeError, StorageError) as exc:
            raise StorageError("review snapshot decisions mismatch") from exc
        last, previous = {}, 0
        for ident in listed:
            row = decisions.get(ident)
            if (row is None or row["recording_id"] != item["recording_id"] or
                    row["kind"] in DECISIONS_OUTSIDE_SNAPSHOT or row["seq"] <= previous):
                raise StorageError("review snapshot decisions mismatch")
            last[row["place_key"]], previous = ident, row["seq"]
        for place_key, ident in in_force.items():
            if last.get(place_key) != ident:
                raise StorageError("review snapshot decisions mismatch")


def validate_copy(path, *, allow_damaged_copies=False, live=False):
    """Проверка копии без записи и запуска восстановленных очередей.

    allow_damaged_copies — только для резерва и восстановления (решение владельца 23.11.2026): повреждённая
    копия правки не отказ, а список damaged_copies в отчёте. Любое другое нарушение — отказ, как прежде.
    live — режим чтения (БД-2): False — файл никто не пишет (своя подготовленная копия, резерв), чтение без
    следов; True — файл может писать открытое соединение (живая база или копия, открытая на запись): живое
    чтение, запись запрещена (_connect_live_readonly); живое чтение выполняется одним снимком базы (Б29-2).
    """
    db = _connect_live_readonly(path) if live else _connect_snapshot_readonly(path)
    try:
        if live:
            db.execute("BEGIN")             # все запросы проверки — из одного момента, снимок берётся при первом чтении
        _check_schema(db)
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise StorageError("integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise StorageError("foreign key check failed")
        checker = Store(db)
        for kind in ("transcript", "review"):
            for row in db.execute(f"SELECT recording_id, revision FROM {kind}_revisions"):
                revision = checker.get_revision(row["recording_id"], kind, row["revision"])
                checker._check_snapshot_refs(revision["payload"])
        for row in db.execute("SELECT conspect_id, revision FROM conspect_revisions"):
            checker.get_conspect(row["conspect_id"], row["revision"])
        for row in db.execute("SELECT * FROM operations"):
            context = _loads(row["context_json"])
            _context(context)
            if (context["author_ref"]["user_id"] != row["author_user_id"] or
                    context["initiated_by"]["user_id"] != row["initiator_user_id"] or
                    context["origin_installation_id"] != row["installation_id"]):
                raise StorageError("operation author reference mismatch")
        joined = 0
        for row in db.execute("SELECT e.event_json, o.kind AS operation_kind FROM review_events e "
                              "JOIN operations o ON o.operation_id=e.operation_id"):
            joined += 1
            if not isinstance(_loads(row["event_json"]), dict):
                raise StorageError("review event must be an object")
            if row["operation_kind"] != "review_event":
                raise StorageError("review event operation mismatch")
        if joined != db.execute("SELECT count(*) FROM review_events").fetchone()[0]:
            raise StorageError("review event without operation")
        _check_review_rows(db, checker)
        for row in db.execute("SELECT record_json, size_bytes FROM hypotheses"):
            if not isinstance(_loads(row["record_json"]), dict):
                raise StorageError("hypothesis record must be an object")
            if len(row["record_json"].encode("utf-8")) != row["size_bytes"]:
                raise StorageError("hypothesis record size mismatch")
        for row in db.execute("SELECT recording_id, source_revision, revision FROM review_revisions"):
            review = checker.get_revision(row["recording_id"], "review", row["revision"])
            source = checker.get_revision(row["recording_id"], "transcript", row["source_revision"])
            validate_pair(source["payload"], review["payload"])
        for row in db.execute("SELECT r.source_revision, v.source_revision AS reviewed "
                              "FROM recordings r JOIN review_revisions v ON v.recording_id=r.recording_id "
                              "AND v.revision=r.review_revision"):
            if row["source_revision"] != row["reviewed"]:
                raise StorageError("incompatible current revisions")
        for version in db.execute("SELECT recording_id, document_revision FROM document_versions"):
            recording_id = version["recording_id"]
            row = checker.get_document(recording_id, version["document_revision"])
            reviewed = checker.get_revision(recording_id, "review", row["review_revision"])
            source = checker.get_revision(recording_id, "transcript", row["source_revision"])
            if reviewed["source_revision"] != row["source_revision"]:
                raise StorageError("document has incompatible snapshots")
            validate_pair(source["payload"], reviewed["payload"])
            hashes = row["hashes"]
            passport = _loads(row["json"])["passport"]
            for key in ("recording_id", "document_revision", "source_revision", "review_revision"):
                if passport[key] != row[key]:
                    raise StorageError("document passport mismatch")
            manifest = _loads(row["manifest"])
            archive_manifest = _loads(row["archive_manifest"])
            if manifest["passport"] != passport or archive_manifest["passport"] != passport:
                raise StorageError("manifest passport mismatch")
            expected = {hashes["md"], hashes["json"]}
            if ({item["sha256"] for item in manifest["files"].values()} != expected or
                    {item["sha256"] for item in archive_manifest["files"].values()} != expected):
                raise StorageError("manifest hash mismatch")
        damaged = damaged_conflict_copies(db)
        if damaged and not allow_damaged_copies:
            prefix = "conspect " if damaged[0]["scope"] == "conspect" else ""
            raise StorageError(prefix + "conflict copy hash mismatch")
        for row in db.execute("SELECT * FROM document_outbox"):
            if row["generation"] != row["document_revision"]:
                raise StorageError("outbox generation mismatch")
            previous = {}
            if row["document_revision"] > 1:
                previous_row = db.execute("SELECT hashes FROM document_versions WHERE recording_id=? "
                                          "AND document_revision=?",
                                          (row["recording_id"], row["document_revision"] - 1)).fetchone()
                if previous_row is None:
                    raise StorageError("missing prior document")
                previous = _loads(previous_row["hashes"])
            expected = {kind: previous.get(kind) for kind in ("md", "json", "manifest")}
            if _loads(row["expected_previous_hashes"]) != expected:
                raise StorageError("outbox expected hash mismatch")
        for row in db.execute("SELECT f.*, r.path AS root_path FROM file_locations f "
                              "JOIN allowed_roots r ON r.root_id=f.root_id"):
            canonical = os.path.normcase(os.path.abspath(os.path.join(row["root_path"], row["relative_path"])))
            if canonical != row["canonical_path"]:
                raise StorageError("file target mismatch")
            if row["confirmed_revision"] is not None:
                doc = db.execute("SELECT hashes FROM document_versions WHERE recording_id=? AND document_revision=?",
                                 (row["recording_id"], row["confirmed_revision"])).fetchone()
                key = _hash_key(row["kind"])
                if doc is None or _loads(doc["hashes"]).get(key) != row["confirmed_hash"]:
                    raise StorageError("confirmed file hash mismatch")
        for row in db.execute(
                "SELECT f.*, r.path AS root_path, c.root_id AS conspect_root, "
                "c.json_relative, c.md_relative FROM conspect_file_locations f "
                "JOIN allowed_roots r ON r.root_id=f.root_id JOIN conspects c USING(conspect_id)"):
            if (row["kind"] not in ("json", "md") or row["root_id"] != row["conspect_root"] or
                    row["relative_path"] != row[row["kind"] + "_relative"]):
                raise StorageError("conspect file registry mismatch")
            canonical = os.path.normcase(os.path.abspath(os.path.join(row["root_path"], row["relative_path"])))
            if canonical != row["canonical_path"]:
                raise StorageError("conspect file target mismatch")
            if row["confirmed_revision"] is not None:
                saved = checker.get_conspect(row["conspect_id"], row["confirmed_revision"])
                if saved[row["kind"] + "_hash"] != row["confirmed_hash"]:
                    raise StorageError("confirmed conspect file hash mismatch")
        for row in db.execute("SELECT conspect_id, root_id, json_relative, md_relative FROM conspects"):
            registered = db.execute(
                "SELECT kind, relative_path FROM conspect_file_locations WHERE conspect_id=? AND root_id=?",
                (row["conspect_id"], row["root_id"])).fetchall()
            if {(item["kind"], item["relative_path"]) for item in registered} != {
                    ("json", row["json_relative"]), ("md", row["md_relative"])}:
                raise StorageError("incomplete conspect file registry")
        for row in db.execute("SELECT o.*, c.root_id AS conspect_root FROM conspect_outbox o "
                              "JOIN conspects c USING(conspect_id)"):
            if row["root_id"] != row["conspect_root"]:
                raise StorageError("conspect outbox root mismatch")
            previous = {}
            if row["revision"] > 1:
                prior = checker.get_conspect(row["conspect_id"], row["revision"] - 1)
                previous = {"json": prior["json_hash"], "md": prior["md_hash"]}
            if _loads(row["expected_previous_hashes"]) != previous:
                raise StorageError("conspect outbox expected hash mismatch")
        return {"integrity": "ok", "foreign_keys": "ok", "schema_version": SCHEMA_VERSION,
                "inactive": bool(db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]),
                **({"damaged_copies": damaged} if damaged else {})}
    except StorageError:
        raise
    except sqlite3.DatabaseError as exc:
        if _is_busy(exc):
            raise Busy("database is busy") from exc
        raise StorageError("invalid or unreadable database") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise StorageError("invalid or unreadable database") from exc
    finally:
        db.close()


def finish_snapshot(staged, *, allow_damaged_copies=False):
    """Довести снимок staged до резерва: пометить неактивным (установки, запуски, корни), validate_copy, убрать
    служебные файлы. -> отчёт validate_copy. Сбой — staged убран (Ф204-2: только свой временный файл)."""
    try:
        target = _connect(staged, "rw")
        try:
            target.execute("BEGIN IMMEDIATE")
            target.execute("UPDATE restore_guard SET locked=1 WHERE id=1")
            target.execute("UPDATE allowed_roots SET requires_remap=1")
            target.execute("UPDATE installations SET active=0")
            target.execute("UPDATE workflow_requests SET state='interrupted', job_id=NULL "
                           "WHERE state IN ('queued', 'starting', 'running')")
            target.execute("UPDATE workflow_runs SET state='interrupted' WHERE state IN ('queued', 'running')")
            target.execute("UPDATE workflow_steps SET state='interrupted' WHERE state IN ('queued', 'running')")
            target.execute("COMMIT")
        except BaseException:
            if target.in_transaction:
                target.execute("ROLLBACK")
            raise
        finally:
            target.close()
        report = validate_copy(staged, allow_damaged_copies=allow_damaged_copies, live=False)  # свой снимок
        _release_wal_files(staged)
    except BaseException:
        # Ф204-2 (слово владельца 26.11.2026): до публикации убрать только свой временный файл этого вызова;
        # назначение, база, другие .incomplete-* и резервы не трогаются; не удалось удалить — файл остаётся
        _remove_unpublished(staged)
        raise
    return report


class Store:
    def __init__(self, db):
        self.db = db
        rows = db.execute("PRAGMA database_list").fetchall()
        self.path = Path(rows[0]["file"]).resolve() if rows and rows[0]["file"] else None

    def close(self):
        """Закрыть соединение. Соединение на запись перед закрытием переносит журнал в основной файл
        (`wal_checkpoint(PASSIVE)`, S267-1, T275-3): если в этот момент открыт читатель, SQLite при закрытии не
        последнего соединения журнал не переносит, а читатель mode=ro перенести его не может — подтверждённое
        оставалось только в -wal, и копия одного state.sqlite3 его теряла. PASSIVE не ждёт и не блокирует: страницы,
        которые ещё читает открытая транзакция чтения, остаются в -wal до следующего закрытия писателя. Сбой
        переноса закрытие не останавливает (данные в -wal целы)."""
        try:
            if not self.db.in_transaction and not self.db.execute("PRAGMA query_only").fetchone()[0]:
                self.db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        except sqlite3.Error:
            pass
        finally:
            self.db.close()

    def current_identity(self):
        """Вернуть единственную активную локальную installation/user привязку."""
        if self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
            raise Conflict("restored copy requires explicit rebind")
        rows = self.db.execute(
            "SELECT i.installation_id, u.user_id, u.display_name "
            "FROM installations i JOIN local_users u ON u.user_id=i.current_user_id "
            "WHERE i.active=1").fetchall()
        if len(rows) != 1:
            raise StorageError("store must have exactly one active installation")
        return dict(rows[0])

    def backup(self, destination, *, allow_damaged_copies=False, on_stage=None):
        """SQLite backup в новый файл; восстановленная копия неактивна.

        Назначение может быть на съёмном диске (БД-7, решение владельца 28.11.2026 по вопросу 8). Тогда копия делается и
        проверяется рядом с базой (SQLite не открывает файлов на съёмном носителе), потом переносится туда байтами
        с проверкой SHA-256 и публикуется без замены. on_stage(этап) — ход для фонового резерва: copy, verify,
        transfer, publish; сбой в нём резерв не прерывает."""
        if self.db.in_transaction:
            raise Conflict("cannot back up an open transaction")
        destination = check_local_path(destination, allow_removable=True)
        if destination.exists():
            raise FileExistsError(destination)
        if _drive_type(destination) == _DRIVE_REMOVABLE and self.path is not None:
            return self._backup_via_local(destination, allow_damaged_copies, on_stage)
        staged = destination.with_name(destination.name + ".incomplete-" + uuid.uuid4().hex)
        report = self._backup_staged(staged, allow_damaged_copies, on_stage)
        try:
            _stage(on_stage, "publish")
            renamed = _publish_new(staged, destination)
        except BaseException:
            _remove_unpublished(staged)
            raise
        if not renamed:
            _drop_published_staging(staged, report)
        return report

    def _backup_via_local(self, destination, allow_damaged_copies, on_stage):
        """Съёмный диск: проверенная копия рядом с базой → байтами на носитель → сверка SHA-256 → публикация."""
        token = uuid.uuid4().hex
        staged = self.path.with_name(self.path.name + ".incomplete-" + token)
        outgoing = destination.with_name(destination.name + ".incomplete-" + token)
        report = self._backup_staged(staged, allow_damaged_copies, on_stage)
        created = False                               # T264-6: удалять при сбое только файл, созданный этим вызовом
        try:
            _stage(on_stage, "transfer")
            expected = _file_sha256(staged)
            with staged.open("rb") as source, outgoing.open("xb") as target:
                created = True
                while True:
                    chunk = source.read(1 << 20)
                    if not chunk:
                        break
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            if _file_sha256(outgoing) != expected:
                raise StorageError("backup copy changed while writing to the removable drive")
            _stage(on_stage, "publish")
            renamed = _publish_new(outgoing, destination)
        except BaseException:
            _remove_unpublished(staged)
            if created:
                try:
                    outgoing.unlink(missing_ok=True)  # свой незаконченный файл на носителе: SQLite его не открывал
                except OSError:
                    pass
            raise
        if not renamed:
            _drop_published_staging(outgoing, report)
        _drop_published_staging(staged, report)
        return report

    def _backup_staged(self, staged, allow_damaged_copies, on_stage):
        """Снимок в новый временный файл staged, пометка «неактивна», validate_copy. Сбой — staged убран."""
        _stage(on_stage, "copy")
        self.snapshot_into(staged)
        _stage(on_stage, "verify")
        return finish_snapshot(staged, allow_damaged_copies=allow_damaged_copies)

    def snapshot_into(self, staged, *, timeout=None):
        """Только снимок SQLite backup API в новый файл staged (создаётся здесь, существующий — отказ).

        Для авторезерва (БД-4(б)): снимок — сразу при запуске, до первой записи процесса; доводка копии
        (finish_snapshot) — потом, в фоне. timeout ограничивает время работы backup API.
        Сбой — staged убран (свой файл этого вызова)."""
        if self.db.in_transaction:
            raise Conflict("cannot back up an open transaction")
        staged = Path(staged)
        with staged.open("xb"):
            pass
        try:
            target = _connect(staged, "rw")
            try:
                if timeout is None:
                    self.db.backup(target)
                else:
                    deadline = time.monotonic() + timeout

                    def check_deadline(status, _remaining, _total):
                        if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
                            raise SnapshotTimeout("SQLite backup deadline exceeded")

                    self.db.backup(target, pages=256, progress=check_deadline, sleep=0.05)
            finally:
                target.close()
        except BaseException:
            _remove_unpublished(staged)
            raise

    def restore_locations(self):
        """Места аудио и те корни документов, у которых нет места аудио."""
        return [dict(row) for row in self.db.execute(
            "SELECT place_id AS root_id, path_spelling AS path, 'audio' AS kind, "
            "(SELECT locked FROM restore_guard WHERE id=1) AS requires_remap FROM audio_places "
            "UNION ALL SELECT root_id, path_spelling, 'documents', requires_remap FROM allowed_roots "
            "WHERE audio_place_id IS NULL ORDER BY path")]

    def rebind_restored_copy(self, root_mapping, installation_id, user_id):
        """Явно переназначить все корни и новую установку в подготовленной копии."""
        import documents
        _uuid(installation_id)
        _uuid(user_id)
        if not isinstance(root_mapping, dict):
            raise ValueError("complete root mapping required")
        existing = self.db.execute("SELECT root_id, path, path_spelling, audio_place_id, place_relative "
                                   "FROM allowed_roots").fetchall()
        locations = self.restore_locations()
        if set(root_mapping) != {row["root_id"] for row in locations}:
            raise ValueError("all roots must be remapped")
        mapped = {key: documents.checked_root(value) for key, value in root_mapping.items()}
        audio_paths = {row["root_id"]: os.path.normcase(str(mapped[row["root_id"]])) for row in locations
                       if row["kind"] == "audio"}
        if len(set(audio_paths.values())) != len(audio_paths) or any(
                path == row["path"] and row["place_id"] != place_id
                for row in self.db.execute("SELECT place_id, path FROM audio_places")
                for place_id, path in audio_paths.items()):
            raise ValueError("audio places must map to distinct folders")
        spelling = {}
        for row in existing:
            root_id, place_id = row["root_id"], row["audio_place_id"]
            relative = row["place_relative"]
            if place_id is None:
                spelling[root_id] = str(mapped[root_id])
                continue
            parts = documents.relative_parts(relative)
            if len(parts) != 1 or not parts[0].endswith(".rus-transcriber"):
                raise ValueError("invalid document folder at audio place")
            child = mapped[place_id] / parts[0]
            if os.path.lexists(child):
                documents.checked_root(child)
            spelling[root_id] = str(child)
        paths = {key: os.path.normcase(value) for key, value in spelling.items()}
        def overlaps(a, b):
            try:
                shared = os.path.commonpath((a, b))
            except ValueError:
                return False
            return shared == a or shared == b
        values = list(paths.values())
        if any(overlaps(a, b) for i, a in enumerate(values) for b in values[i + 1:]):
            raise ValueError("restored roots overlap")
        # Место аудио на тот же путь — обычная работа (аудио уже там): его папка документов сопоставляется сама себе.
        # Отказ — только вложению разных путей.
        same = {row["root_id"] for row in existing
                if row["audio_place_id"] is not None and paths[row["root_id"]] == row["path"]}
        for root_id, new in paths.items():
            for row in existing:
                if not (row["root_id"] == root_id and root_id in same) and overlaps(new, row["path"]):
                    raise ValueError(
                        f"новая папка «{spelling[root_id]}» и прежняя «{row['path_spelling']}» совпадают или вложены "
                        "одна в другую. Для места аудио можно указать ту же папку, где аудио лежит сейчас; "
                        "иначе выберите папку вне прежних мест")
        with self._transaction():
            if not self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
                raise Conflict("store is not an inactive restore")
            if self.db.execute("SELECT 1 FROM installations WHERE installation_id=?",
                               (installation_id,)).fetchone():
                raise Conflict("new installation ID required")
            if not self.db.execute("SELECT 1 FROM local_users WHERE user_id=?", (user_id,)).fetchone():
                raise ValueError("unknown user")
            for root_id, path in paths.items():
                self.db.execute("UPDATE allowed_roots SET path=?, path_spelling=?, requires_remap=0 WHERE root_id=?",
                                (path, spelling[root_id], root_id))
                if root_id in same:
                    # S356-1: файлы записанных ревизий уже на месте, их подтверждения верны; в очередь — только
                    # недописанное, иначе старая ревизия встретит на диске последнюю и даст ложный конфликт
                    for table in ("document_outbox", "conspect_outbox"):
                        self.db.execute(f"UPDATE {table} SET state='pending', error_code=NULL "
                                        "WHERE root_id=? AND state NOT IN ('conflict', 'synced')", (root_id,))
                    continue
                for table in ("document_outbox", "conspect_outbox"):
                    self.db.execute(f"UPDATE {table} SET state='pending', error_code=NULL "
                                    "WHERE root_id=? AND state!='conflict'", (root_id,))
                for location in self.db.execute("SELECT relative_path FROM file_locations WHERE root_id=?",
                                                (root_id,)).fetchall():
                    canonical = os.path.normcase(os.path.abspath(os.path.join(path, location["relative_path"])))
                    self.db.execute("UPDATE file_locations SET canonical_path=?, confirmed_revision=NULL, "
                                    "confirmed_hash=NULL, generation=0 WHERE root_id=? AND relative_path=?",
                                    (canonical, root_id, location["relative_path"]))
                for location in self.db.execute(
                        "SELECT relative_path FROM conspect_file_locations WHERE root_id=?",
                        (root_id,)).fetchall():
                    canonical = os.path.normcase(os.path.abspath(os.path.join(path, location["relative_path"])))
                    self.db.execute(
                        "UPDATE conspect_file_locations SET canonical_path=?, confirmed_revision=NULL, "
                        "confirmed_hash=NULL, generation=0 WHERE root_id=? AND relative_path=?",
                        (canonical, root_id, location["relative_path"]))
            for row in locations:
                if row["kind"] != "audio":
                    continue
                place_id = row["root_id"]
                place = mapped[place_id]
                self.db.execute("UPDATE audio_places SET path=?, path_spelling=? WHERE place_id=?",
                                (os.path.normcase(str(place)), str(place), place_id))
                for audio in self.db.execute("SELECT recording_id, audio_relative FROM recordings WHERE audio_root_id=?",
                                             (place_id,)).fetchall():
                    parts = documents.relative_parts(audio["audio_relative"])
                    location = os.path.normcase(str(place.joinpath(*parts)))
                    self.db.execute("UPDATE recordings SET location=? WHERE recording_id=?",
                                    (location, audio["recording_id"]))
            self.db.execute("INSERT INTO installations VALUES (?, ?, 1)", (installation_id, user_id))
            self.db.execute("UPDATE restore_guard SET locked=0 WHERE id=1")
        return spelling

    @contextmanager
    def _transaction(self):
        if self.db.in_transaction:
            name = "sp_" + uuid.uuid4().hex
            self.db.execute("SAVEPOINT " + name)
            try:
                yield
                self.db.execute("RELEASE SAVEPOINT " + name)
            except BaseException:
                self.db.execute("ROLLBACK TO SAVEPOINT " + name)
                self.db.execute("RELEASE SAVEPOINT " + name)
                raise
            return
        try:
            self.db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if _is_busy(exc):
                raise Busy("database is busy") from exc
            raise StorageError("cannot begin transaction") from exc
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def create_user(self, display_name):
        if not isinstance(display_name, str):
            raise ValueError("name must be text")
        ident = str(uuid.uuid4())
        with self._transaction():
            if self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
                raise Conflict("restored copy is inactive")
            now = _now()
            self.db.execute("INSERT INTO local_users VALUES (?, ?, ?, ?)", (ident, display_name, now, now))
        return ident

    def list_users(self):
        """Участники базы (local_users) по имени. -> [{"user_id", "display_name"}]"""
        return [dict(row) for row in self.db.execute(
            "SELECT user_id, display_name FROM local_users ORDER BY display_name COLLATE NOCASE, created_at")]

    def add_participant(self, display_name):
        """Новый участник со страницы карточек (план Р, OR-2): имя без крайних пробелов, не пустое и не совпадающее
        с именем другого участника без учёта регистра (иначе в отчёте два неразличимых имени). Ролей нет.
        -> {"user_id", "display_name"}; отказ — Refused с текстом для человека."""
        if not isinstance(display_name, str):
            raise ValueError("name must be text")
        name = " ".join(display_name.split())
        if not name:
            raise Refused(PARTICIPANT_EMPTY)
        ident = str(uuid.uuid4())
        with self._transaction():
            if self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
                raise Refused(PARTICIPANT_RESTORED)
            for (existing,) in self.db.execute("SELECT display_name FROM local_users"):
                if " ".join(existing.split()).casefold() == name.casefold():
                    raise Refused(PARTICIPANT_EXISTS.format(name=existing))
            now = _now()
            self.db.execute("INSERT INTO local_users VALUES (?, ?, ?, ?)", (ident, name, now, now))
        return {"user_id": ident, "display_name": name}

    def rename_user(self, user_id, display_name):
        _uuid(user_id)
        if not isinstance(display_name, str):
            raise ValueError("name must be text")
        with self._transaction():
            if self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
                raise Conflict("restored copy is inactive")
            cur = self.db.execute("UPDATE local_users SET display_name=?, updated_at=? WHERE user_id=?",
                                  (display_name, _now(), user_id))
            if cur.rowcount != 1:
                raise KeyError(user_id)

    def bind_installation(self, installation_id, user_id):
        _uuid(installation_id)
        _uuid(user_id)
        with self._transaction():
            if self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
                raise Conflict("restore copy requires explicit rebind")
            if not self.db.execute("SELECT 1 FROM local_users WHERE user_id=?", (user_id,)).fetchone():
                raise ValueError("unknown user")
            self.db.execute("INSERT INTO installations VALUES (?, ?, 1) "
                            "ON CONFLICT(installation_id) DO UPDATE SET current_user_id=excluded.current_user_id, active=1",
                            (installation_id, user_id))

    def register_root(self, path):
        """Явно зарегистрировать существующий корень; без создания каталогов."""
        import documents
        root = documents.checked_root(path)
        normalized = os.path.normcase(str(root))
        root_id = str(uuid.uuid4())
        with self._transaction():
            if self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
                raise Conflict("restore copy requires explicit rebind")
            existing = self.db.execute("SELECT path FROM allowed_roots").fetchall()
            for row in existing:
                registered = os.path.normcase(row["path"])
                if registered == normalized:
                    raise Conflict("root already registered")
                try:
                    shared = os.path.commonpath((normalized, registered))
                except ValueError:
                    continue
                if shared in (normalized, registered):
                    raise Conflict("root overlaps an existing root")
            self.db.execute("INSERT INTO allowed_roots(root_id, path, path_spelling) VALUES (?, ?, ?)",
                            (root_id, normalized, str(root)))
        return root_id

    def get_or_register_root(self, path):
        """Переиспользовать точный разрешённый корень или зарегистрировать новый."""
        import documents
        root = documents.checked_root(path)
        normalized = os.path.normcase(str(root))
        row = self.db.execute("SELECT root_id FROM allowed_roots WHERE path=?", (normalized,)).fetchone()
        if row is not None:
            if self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
                raise Conflict("restore copy requires explicit rebind")
            return row["root_id"]
        try:
            return self.register_root(root)
        except Conflict:
            # Другой процесс мог зарегистрировать тот же корень между чтением и вставкой.
            row = self.db.execute("SELECT root_id FROM allowed_roots WHERE path=?", (normalized,)).fetchone()
            if row is not None:
                return row["root_id"]
            raise

    def capture_context(self, installation_id, actor_kind, user_id=None):
        """Контекст действия. user_id — участник, выбранный для этого действия (страница, голосовой разбор; план Р,
        А1): только у действия человека; без него — пользователь установки. Неизвестный участник — Refused."""
        _uuid(installation_id)
        if actor_kind not in ACTOR_KINDS:
            raise ValueError("invalid actor kind")
        if user_id is not None and actor_kind != "human":
            raise ValueError("participant is only for a human action")
        row = self.db.execute("SELECT u.user_id, u.display_name FROM installations i "
                              "JOIN local_users u ON u.user_id=i.current_user_id "
                              "WHERE i.installation_id=? AND i.active=1", (installation_id,)).fetchone()
        if row is None:
            raise KeyError(installation_id)
        if user_id is not None:
            try:
                _uuid(user_id)
            except (ValueError, TypeError):
                raise Refused(PARTICIPANT_UNKNOWN) from None
            row = self.db.execute("SELECT user_id, display_name FROM local_users WHERE user_id=?",
                                  (user_id,)).fetchone()
            if row is None:
                raise Refused(PARTICIPANT_UNKNOWN)
        known = {"user_id": row["user_id"], "user_name_snapshot": row["display_name"]}
        unknown = {"user_id": None, "user_name_snapshot": None}
        return {"actor_kind": actor_kind, "author_ref": known if actor_kind == "human" else unknown,
                "initiated_by": unknown if actor_kind == "human" else known,
                "origin_installation_id": installation_id}

    def _check_context_refs(self, ctx, *, require_active=True):
        if self.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
            raise Conflict("restored copy is inactive")
        for field in ("author_ref", "initiated_by"):
            ident = ctx[field]["user_id"]
            if ident is not None and not self.db.execute(
                    "SELECT 1 FROM local_users WHERE user_id=?", (ident,)).fetchone():
                raise ValueError("unknown user reference")
        ident = ctx["origin_installation_id"]
        if ident is not None:
            query = "SELECT 1 FROM installations WHERE installation_id=?"
            if require_active:
                query += " AND active=1"
            if not self.db.execute(query, (ident,)).fetchone():
                raise ValueError("unknown installation reference")

    def _check_document_conflict(self, recording_id):
        if self.db.execute("SELECT 1 FROM document_outbox WHERE recording_id=? AND state='conflict'",
                           (recording_id,)).fetchone():
            raise Conflict("unresolved document conflict")

    def resolve_document_conflict(self, conflict_id, operation_id, context, *, without_copy=False):
        """Сохранённые внешние байты остаются в БД; повтор сверит их хэш перед заменой.

        without_copy — файл был больше предела и копии нет: решение принимается только по просьбе вызывающего,
        который проверил, что файл уже равен версии программы. Позже писатель такой файл не заменит: без копии
        он видит «испорченную копию» и останавливается."""
        _uuid(conflict_id)
        _uuid(operation_id)
        _context(context)
        if context["actor_kind"] != "human":
            raise ValueError("conflict resolution requires a human action")
        digest = _hash({"conflict_id": conflict_id, "context": context})
        with self._transaction():
            replay = self._replay(operation_id, "resolve_document_conflict", digest)
            if replay is not None:
                return replay
            self._check_context_refs(context)
            row = self.db.execute("SELECT * FROM document_conflicts WHERE conflict_id=?",
                                  (conflict_id,)).fetchone()
            if row is None:
                raise KeyError(conflict_id)
            if row["kind"].startswith("archive_"):
                raise Conflict("immutable archive conflict requires separate resolution")
            if row["observed_bytes"] is None:
                if not without_copy:
                    raise Conflict("external file too large to preserve; manual resolution required")
            elif (len(row["observed_bytes"]) != row["observed_size"] or
                    _hash_bytes(row["observed_bytes"]) != row["observed_hash"]):
                raise StorageError("document conflict copy hash mismatch")
            if row["resolution_operation_id"] is not None:
                raise Conflict("conflict already resolved")
            result = {"recording_id": row["recording_id"], "document_revision": row["document_revision"]}
            self._insert_operation(operation_id, "resolve_document_conflict", digest, context, result)
            self.db.execute("UPDATE document_conflicts SET resolution_operation_id=? WHERE conflict_id=?",
                            (operation_id, conflict_id))
            self.db.execute("UPDATE file_locations SET conflict=0 WHERE recording_id=? AND relative_path=?",
                            (row["recording_id"], row["relative_path"]))
            remaining = self.db.execute(
                "SELECT 1 FROM document_conflicts WHERE recording_id=? AND document_revision=? "
                "AND resolution_operation_id IS NULL", (row["recording_id"], row["document_revision"])).fetchone()
            if remaining is None:
                self.db.execute("UPDATE document_outbox SET state='pending', error_code=NULL "
                                "WHERE recording_id=? AND document_revision=? AND state='conflict'",
                                (row["recording_id"], row["document_revision"]))
            return result

    def resolve_conspect_conflict(self, conflict_id, operation_id, context, *, without_copy=False):
        """Зафиксировать решение человека; повторно заменять только те же внешние байты.

        without_copy — как у resolve_document_conflict: копии нет (файл больше предела), файл уже равен версии."""
        _uuid(conflict_id)
        _uuid(operation_id)
        _context(context)
        if context["actor_kind"] != "human":
            raise ValueError("conflict resolution requires a human action")
        digest = _hash({"conflict_id": conflict_id, "context": context})
        with self._transaction():
            replay = self._replay(operation_id, "resolve_conspect_conflict", digest)
            if replay is not None:
                return replay
            self._check_context_refs(context)
            row = self.db.execute("SELECT * FROM conspect_conflicts WHERE conflict_id=?",
                                  (conflict_id,)).fetchone()
            if row is None:
                raise KeyError(conflict_id)
            if row["observed_bytes"] is None:
                if not without_copy:
                    raise Conflict("external file too large to preserve; manual resolution required")
            elif (len(row["observed_bytes"]) != row["observed_size"] or
                    _hash_bytes(row["observed_bytes"]) != row["observed_hash"]):
                raise StorageError("conspect conflict copy hash mismatch")
            if row["resolution_operation_id"] is not None:
                raise Conflict("conflict already resolved")
            result = {"conspect_id": row["conspect_id"], "revision": row["revision"]}
            self._insert_operation(operation_id, "resolve_conspect_conflict", digest, context, result)
            self.db.execute("UPDATE conspect_conflicts SET resolution_operation_id=? WHERE conflict_id=?",
                            (operation_id, conflict_id))
            remaining = self.db.execute(
                "SELECT 1 FROM conspect_conflicts WHERE conspect_id=? AND revision=? "
                "AND resolution_operation_id IS NULL", (row["conspect_id"], row["revision"])).fetchone()
            if remaining is None:
                self.db.execute("UPDATE conspect_outbox SET state='pending', "
                                "error_code=CASE WHEN error_code LIKE 'restore_pending:%' "
                                "THEN error_code ELSE NULL END "
                                "WHERE conspect_id=? AND revision=? AND state='conflict'",
                                (row["conspect_id"], row["revision"]))
            return result

    def _check_snapshot_refs(self, value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ("author_ref", "initiated_by"):
                    _ref(item)
                    ident = item["user_id"]
                    if ident is not None and not self.db.execute(
                            "SELECT 1 FROM local_users WHERE user_id=?", (ident,)).fetchone():
                        raise ValueError("unknown snapshot user reference")
                elif key == "origin_installation_id":
                    if item is not None:
                        _uuid(item)
                        if not self.db.execute("SELECT 1 FROM installations WHERE installation_id=?",
                                               (item,)).fetchone():
                            raise ValueError("unknown snapshot installation reference")
                else:
                    self._check_snapshot_refs(item)
        elif isinstance(value, list):
            for item in value:
                self._check_snapshot_refs(item)

    def _replay(self, operation_id, kind, digest):
        row = self.db.execute("SELECT kind, parameters_hash, result_json FROM operations "
                              "WHERE operation_id=?", (operation_id,)).fetchone()
        if row:
            if row["kind"] != kind or row["parameters_hash"] != digest:
                raise Conflict("operation_id reused with different parameters")
            return _loads(row["result_json"])
        return None

    def _insert_operation(self, operation_id, kind, digest, context, result):
        self.db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (operation_id, kind, digest, _json(context), _json(result),
                         context["author_ref"]["user_id"], context["initiated_by"]["user_id"],
                         context["origin_installation_id"], _now()))

    def create_recording(self, recording_id, location, transcript, review, operation_id, context,
                         *, _document_spec=None, _encoded_revisions=None):
        _uuid(recording_id)
        _uuid(operation_id)
        _context(context)
        if not isinstance(location, str) or not location:
            raise ValueError("location required")
        _snapshot(transcript, TRANSCRIPT_FIELDS)
        _snapshot(review, REVIEW_FIELDS)
        validate_pair(transcript, review)
        params = {"recording_id": recording_id, "location": location, "transcript": transcript,
                  "review": review, "context": context, "document_spec": _document_spec}
        digest = _hash(params)
        text, places = _encoded_revisions or _encode_revisions(transcript, review)
        with self._transaction():
            replay = self._replay(operation_id, "create", digest)
            if replay is not None:
                return replay
            self._check_context_refs(context)
            self._check_document_conflict(recording_id)
            self._check_snapshot_refs(transcript)
            self._check_snapshot_refs(review)
            if self.db.execute("SELECT 1 FROM recordings WHERE recording_id=?", (recording_id,)).fetchone():
                raise Conflict("recording already exists")
            result = {"recording_id": recording_id, "source_revision": 1, "review_revision": 1}
            self._insert_operation(operation_id, "create", digest, context, result)
            audio_root_id = audio_relative = None
            if _document_spec and _document_spec.get("audio_path") is not None:
                import documents
                document_root_id = _document_spec["root_id"]
                root = self.db.execute("SELECT path_spelling, audio_place_id FROM allowed_roots "
                                       "WHERE root_id=? AND requires_remap=0", (document_root_id,)).fetchone()
                if root is None:
                    raise Conflict("document root is not confirmed")
                audio_path = Path(_document_spec["audio_path"])
                if not audio_path.is_absolute() or os.path.normcase(str(audio_path)) != location:
                    raise ValueError("audio binding does not match recording location")
                place = audio_path.parent
                place_relative = Path(root["path_spelling"]).relative_to(place).as_posix()
                if os.path.normcase(place_relative) != os.path.normcase(
                        audio_path.stem + ".rus-transcriber"):
                    raise ValueError("invalid document folder at audio place")
                place_key = os.path.normcase(str(place))
                place_row = self.db.execute("SELECT place_id FROM audio_places WHERE path=?", (place_key,)).fetchone()
                audio_root_id = place_row["place_id"] if place_row else str(uuid.uuid4())
                if root["audio_place_id"] not in (None, audio_root_id):
                    raise Conflict("document root is already bound to another audio place")
                if place_row is None:
                    self.db.execute("INSERT INTO audio_places VALUES (?, ?, ?)", (audio_root_id, place_key, str(place)))
                self.db.execute("UPDATE allowed_roots SET audio_place_id=?, place_relative=? WHERE root_id=?",
                                (audio_root_id, place_relative, document_root_id))
                audio_relative = audio_path.name
                if documents.relative_parts(audio_relative) != (audio_relative,):
                    raise ValueError("invalid audio file name")
            self.db.execute("INSERT INTO recordings(recording_id, location, audio_root_id, audio_relative, "
                            "source_revision, review_revision) VALUES (?, ?, ?, ?, 1, 1)",
                            (recording_id, location, audio_root_id, audio_relative))
            self.db.execute("INSERT INTO transcript_revisions(recording_id, revision, payload, payload_hash, "
                            "list_summary, operation_id) VALUES (?, 1, ?, ?, ?, ?)",
                            (recording_id, *text, operation_id))
            self.db.execute("INSERT INTO review_revisions(recording_id, revision, source_revision, payload, payload_hash, "
                            "list_summary, operation_id) VALUES (?, 1, 1, ?, ?, ?, ?)",
                            (recording_id, *places, operation_id))
            return result

    def commit_change(self, recording_id, expected_versions, operation_id, context,
                      *, transcript=None, review=None, decisions=None, _restore_from=None, _document_spec=None,
                      _encoded_revisions=None):
        """Новая ревизия стенограммы и/или разбора. decisions — строки решений с уже выделенными decision_id (план Р,
        SV-5): пишутся после ревизий в той же транзакции, result_review_revision — новая ревизия разбора. При возврате
        версии (_restore_from) здесь же пишется строка restored (TR-10)."""
        _uuid(recording_id)
        _uuid(operation_id)
        _context(context)
        if (not isinstance(expected_versions, dict) or
                set(expected_versions) != {"source_revision", "review_revision"} or
                any(type(v) is not int or v < 1 for v in expected_versions.values())):
            raise ValueError("expected source and review revisions required")
        if transcript is None and review is None:
            raise ValueError("no change")
        if transcript is not None:
            _snapshot(transcript, TRANSCRIPT_FIELDS)
            if review is None:
                raise ValueError("source change requires compatible review snapshot")
        if review is not None:
            _snapshot(review, REVIEW_FIELDS)
        decisions = _decision_batch(decisions)
        if decisions and review is None:
            raise ValueError("review decisions require a review snapshot")
        params = {"recording_id": recording_id, "expected_versions": expected_versions,
                  "context": context, "transcript": transcript, "review": review,
                  "restore_from": _restore_from, "document_spec": _document_spec}
        if decisions:
            params["decisions"] = decisions
        digest = _hash(params)
        text, places = _encoded_revisions or _encode_revisions(transcript, review)
        with self._transaction():
            replay = self._replay(operation_id, "change", digest)
            if replay is not None:
                return replay
            self._check_context_refs(context)
            self._check_document_conflict(recording_id)
            self._check_snapshot_refs(transcript)
            self._check_snapshot_refs(review)
            row = self.db.execute("SELECT source_revision, review_revision FROM recordings "
                                  "WHERE recording_id=?", (recording_id,)).fetchone()
            if row is None:
                raise KeyError(recording_id)
            if dict(row) != expected_versions:
                raise Conflict("stale revisions")
            current_transcript = (transcript if transcript is not None else
                                  self.get_revision(recording_id, "transcript",
                                                    row["source_revision"])["payload"])
            validate_pair(current_transcript, review)
            if _restore_from is not None:
                old_source, old_review = _restore_from
                old_t = self.get_revision(recording_id, "transcript", old_source)
                old_r = self.get_revision(recording_id, "review", old_review)
                if (old_r["source_revision"] != old_source or old_t["payload"] != transcript
                        or old_r["payload"] != review):
                    raise Conflict("restore tuple is incompatible")
            source = row["source_revision"] + (transcript is not None)
            rev = row["review_revision"] + (review is not None)
            result = {"recording_id": recording_id, "source_revision": source, "review_revision": rev}
            self._insert_operation(operation_id, "change", digest, context, result)
            if transcript is not None:
                self.db.execute("INSERT INTO transcript_revisions(recording_id, revision, parent_revision, payload, "
                                "payload_hash, list_summary, operation_id, restored_from) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (recording_id, source, row["source_revision"], *text, operation_id,
                                 _restore_from[0] if _restore_from else None))
            if review is not None:
                self.db.execute("INSERT INTO review_revisions(recording_id, revision, parent_revision, source_revision, "
                                "payload, payload_hash, list_summary, operation_id, restored_from) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                (recording_id, rev, row["review_revision"], source, *places, operation_id,
                                 _restore_from[1] if _restore_from else None))
            self.db.execute("UPDATE recordings SET source_revision=?, review_revision=? WHERE recording_id=?",
                            (source, rev, recording_id))
            for item in decisions:
                self._insert_review_decision(recording_id, {**item, "result_review_revision": rev}, operation_id)
            if _restore_from is not None:
                self._insert_review_decision(recording_id, restored_decision(operation_id, rev, _restore_from[1]),
                                             operation_id)
                self._withdraw_after_restore(recording_id, _restore_from[1], review, operation_id, context)
            return result

    def restore_as_new_revision(self, recording_id, source_revision, review_revision,
                                expected_versions, operation_id, context):
        old_t = self.get_revision(recording_id, "transcript", source_revision)
        old_r = self.get_revision(recording_id, "review", review_revision)
        if old_r["source_revision"] != source_revision:
            raise Conflict("restore tuple is incompatible")
        return self.commit_change(recording_id, expected_versions, operation_id, context,
                                  transcript=old_t["payload"], review=old_r["payload"],
                                  _restore_from=(source_revision, review_revision))

    def _insert_document_version(self, recording_id, revision, source_revision, review_revision,
                                 blobs, hashes, operation_id):
        self.db.execute("INSERT INTO document_versions(recording_id, document_revision, source_revision, "
                        "review_revision, md, json, manifest, archive_manifest, hashes, operation_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (recording_id, revision, source_revision, review_revision, *blobs, _json(hashes), operation_id))

    def _insert_prepared_document(self, recording_id, revision, source_revision, review_revision,
                                  prepared, blobs, root_id, operation_id):
        latest = self.db.execute("SELECT COALESCE(MAX(document_revision), 0) FROM document_versions "
                                 "WHERE recording_id=?", (recording_id,)).fetchone()[0]
        if latest + 1 != revision:
            raise Conflict("document revision changed")
        if revision > 1:
            prev = self.db.execute("SELECT root_id FROM document_outbox WHERE recording_id=? "
                                   "AND document_revision=?", (recording_id, revision - 1)).fetchone()
            if prev is None or prev["root_id"] != root_id:
                raise Conflict("document generations require a single registered root")
        self._insert_document_version(recording_id, revision, source_revision, review_revision,
                                      blobs, prepared["hashes"], operation_id)
        self._enqueue_document(recording_id, revision, root_id, prepared["hashes"], prepared["paths"])

    def _enqueue_document(self, recording_id, revision, root_id, hashes, paths):
        import documents
        previous = self.get_document(recording_id, revision - 1)["hashes"] if revision > 1 else {}
        archives = documents.archive_paths(recording_id, revision)
        entries = [(kind, path) for kind, path in paths.items()]
        entries += [("archive_" + kind, path) for kind, path in archives.items()]
        root = self.db.execute("SELECT path FROM allowed_roots WHERE root_id=?", (root_id,)).fetchone()
        if root is None:
            raise ValueError("unknown root")
        for kind, path in entries:
            canonical = os.path.normcase(os.path.abspath(os.path.join(root["path"], path)))
            if self.db.execute("SELECT 1 FROM conspect_file_locations WHERE canonical_path=?",
                               (canonical,)).fetchone():
                raise Conflict("file target collides with conspect")
            self.db.execute("INSERT OR IGNORE INTO file_locations(root_id,relative_path,canonical_path,recording_id,kind) "
                            "VALUES (?, ?, ?, ?, ?)", (root_id, path, canonical, recording_id, kind))
            row = self.db.execute("SELECT recording_id,kind FROM file_locations "
                                  "WHERE root_id=? AND relative_path=?", (root_id, path)).fetchone()
            if row is None or row["recording_id"] != recording_id or row["kind"] != kind:
                raise Conflict("file target collision")
        self.db.execute("INSERT INTO document_outbox(recording_id, document_revision, root_id, state, "
                        "generation, expected_previous_hashes) VALUES (?, ?, ?, 'pending', ?, ?)",
                        (recording_id, revision, root_id, revision,
                         _json({kind: previous.get(kind) for kind in paths})))

    def _document_result(self, operation_id, result):
        row = self.db.execute("SELECT d.document_revision, o.state FROM document_versions d "
                              "JOIN document_outbox o USING(recording_id, document_revision) "
                              "WHERE d.operation_id=?", (operation_id,)).fetchone()
        if row is None:
            raise StorageError("operation has no queued document")
        return {**result, "document_revision": row["document_revision"],
                "document_sync": row["state"]}

    def create_recording_with_document(self, recording_id, location, transcript, review,
                                       operation_id, context, *, root_id, generated_at,
                                       document_paths=None, audio_path=None):
        import documents
        _uuid(root_id)
        spec = {"root_id": root_id, "generated_at": generated_at,
                "document_paths": document_paths}
        if audio_path is not None:
            spec["audio_path"] = str(audio_path)
        params = {"recording_id": recording_id, "location": location, "transcript": transcript,
                  "review": review, "context": context, "document_spec": spec}
        digest = _hash(params)
        replay = self._replay(operation_id, "create", digest)
        if replay is not None:
            return self._document_result(operation_id, replay)
        prepared = documents.prepare(recording_id, 1, 1, 1, transcript, review, context, context, generated_at,
                                     document_paths=document_paths)
        blobs = tuple(_pack(prepared[field]) for field in DOCUMENT_BLOB_FIELDS)
        encoded_revisions = _encode_revisions(transcript, review)
        with self._transaction():
            replay = self._replay(operation_id, "create", digest)
            if replay is not None:
                return self._document_result(operation_id, replay)
            result = self.create_recording(recording_id, location, transcript, review,
                                           operation_id, context, _document_spec=spec,
                                           _encoded_revisions=encoded_revisions)
            self._insert_prepared_document(recording_id, 1, 1, 1, prepared, blobs, root_id, operation_id)
            return self._document_result(operation_id, result)

    def commit_change_with_document(self, recording_id, expected_versions, operation_id, context,
                                    *, transcript=None, review=None, decisions=None, root_id, generated_at,
                                    _restore_from=None):
        import documents
        _uuid(root_id)
        spec = {"root_id": root_id, "generated_at": generated_at}
        decisions = _decision_batch(decisions)
        params = {"recording_id": recording_id, "expected_versions": expected_versions,
                  "context": context, "transcript": transcript, "review": review,
                  "restore_from": _restore_from, "document_spec": spec}
        if decisions:
            params["decisions"] = decisions
        digest = _hash(params)
        replay = self._replay(operation_id, "change", digest)
        if replay is not None:
            return self._document_result(operation_id, replay)
        old_t = self.get_revision(recording_id, "transcript", expected_versions["source_revision"])
        old_r = self.get_revision(recording_id, "review", expected_versions["review_revision"])
        if old_r["source_revision"] != old_t["revision"]:
            raise Conflict("snapshot tuple is incompatible")
        if transcript is not None and review is None:
            raise ValueError("source change requires review")
        if transcript is None and review is None:
            raise ValueError("no change")
        next_t = transcript if transcript is not None else old_t["payload"]
        next_r = review if review is not None else old_r["payload"]
        source_rev = old_t["revision"] + (transcript is not None)
        review_rev = old_r["revision"] + (review is not None)
        source_ctx = context if transcript is not None else old_t["context"]
        review_ctx = context if review is not None else old_r["context"]
        origin = (self.get_revision(recording_id, "transcript", _restore_from[0])
                  if _restore_from else old_t)
        while origin["restored_from"] is not None:
            origin = self.get_revision(recording_id, "transcript", origin["restored_from"])
        content_ctx = context if transcript is not None and _restore_from is None else origin["context"]
        revision = self.db.execute("SELECT COALESCE(MAX(document_revision),0)+1 "
                                   "FROM document_versions WHERE recording_id=?", (recording_id,)).fetchone()[0]
        annotation = (_loads(self.get_document(recording_id, revision - 1)["json"])["annotation"]
                      if revision > 1 else None)
        document_paths = (documents.current_paths_from_document(
            self.get_document(recording_id, revision - 1), recording_id) if revision > 1 else None)
        decision_rows = self.review_decision_rows(recording_id)
        decision_rows += [{**item, "operation_id": operation_id, "result_review_revision": review_rev,
                           "author": context, "created_at": None} for item in decisions]
        if _restore_from is not None:
            decision_rows.append({**restored_decision(operation_id, review_rev, _restore_from[1]),
                                  "operation_id": operation_id, "author": context, "created_at": None})
        answer_rows = self.review_answer_rows(recording_id)
        prepared = documents.prepare(recording_id, source_rev, review_rev, revision,
                                     next_t, next_r, source_ctx, review_ctx, generated_at,
                                     source_content_context=content_ctx, annotation=annotation,
                                     document_paths=document_paths,
                                     review_rows={"answers": answer_rows, "decisions": decision_rows})
        blobs = tuple(_pack(prepared[field]) for field in DOCUMENT_BLOB_FIELDS)
        encoded_revisions = _encode_revisions(transcript, review)
        with self._transaction():
            replay = self._replay(operation_id, "change", digest)
            if replay is not None:
                return self._document_result(operation_id, replay)
            if annotation is not None:
                self._check_context_refs(annotation["context"], require_active=False)
                self.get_revision(recording_id, "transcript", annotation["source_revision"])
            if self._review_rows_changed(recording_id, answer_rows, decisions):
                raise Conflict(REVIEW_ROWS_CHANGED)
            result = self.commit_change(recording_id, expected_versions, operation_id, context,
                                        transcript=transcript, review=review, decisions=decisions,
                                        _restore_from=_restore_from, _document_spec=spec,
                                        _encoded_revisions=encoded_revisions)
            self._insert_prepared_document(recording_id, revision, source_rev, review_rev,
                                           prepared, blobs, root_id, operation_id)
            return self._document_result(operation_id, result)

    def restore_with_document(self, recording_id, source_revision, review_revision, expected_versions,
                              operation_id, context, *, root_id, generated_at):
        old_t = self.get_revision(recording_id, "transcript", source_revision)
        old_r = self.get_revision(recording_id, "review", review_revision)
        if old_r["source_revision"] != source_revision:
            raise Conflict("restore tuple is incompatible")
        return self.commit_change_with_document(
            recording_id, expected_versions, operation_id, context, transcript=old_t["payload"],
            review=old_r["payload"], root_id=root_id, generated_at=generated_at,
            _restore_from=(source_revision, review_revision))

    def append_review_event(self, recording_id, event, operation_id, context, *,
                            expected_versions=None, review=None, same=None):
        """Добавить событие карточки в таблицу событий без ревизии разбора.

        review — новый снимок разбора, когда событие меняет прослушанные отрезки (heard): тогда в той же
        транзакции пишется ревизия разбора (как commit_change, с проверкой expected_versions).
        same — поля, по которым событие считается повтором (показ карточки, Р5): если у записи уже есть событие с
        теми же значениями, ничего не пишется и возвращается его seq с duplicate=True."""
        _uuid(recording_id)
        _uuid(operation_id)
        _context(context)
        if not isinstance(event, dict):
            raise ValueError("review event must be an object")
        encoded = _json(event)
        if len(encoded.encode("utf-8")) > MAX_REVIEW_EVENT_BYTES:
            raise ValueError("review event is too large")
        if review is not None and expected_versions is None:
            raise ValueError("expected source and review revisions required")
        digest = _hash({"recording_id": recording_id, "event": event, "context": context,
                        "expected_versions": expected_versions, "review": review})
        encoded_revisions = _encode_revisions(None, review)
        with self._transaction():
            replay = self._replay(operation_id, "review_event", digest)
            if replay is not None:
                return replay
            self._check_context_refs(context)
            if same is not None:
                for row in self.db.execute("SELECT seq, event_json FROM review_events WHERE recording_id=? "
                                           "ORDER BY seq", (recording_id,)):
                    old = _loads(row["event_json"])
                    if all(old.get(key) == value for key, value in same.items()):
                        return {"recording_id": recording_id, "seq": row["seq"], "duplicate": True}
            if review is not None:
                # ревизия разбора — своей операцией, ключ выводится из ключа события: повтор события её не удвоит
                self.commit_change(recording_id, expected_versions,
                                   str(uuid.uuid5(uuid.UUID(operation_id), "review-change")), context, review=review,
                                   _encoded_revisions=encoded_revisions)
            row = self.db.execute("SELECT review_revision FROM recordings WHERE recording_id=?",
                                  (recording_id,)).fetchone()
            if row is None:
                raise KeyError(recording_id)
            seq = self.db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM review_events WHERE recording_id=?",
                                  (recording_id,)).fetchone()[0]
            result = {"recording_id": recording_id, "seq": seq, "review_revision": row["review_revision"]}
            self._insert_operation(operation_id, "review_event", digest, context, result)
            self.db.execute("INSERT INTO review_events VALUES (?, ?, ?, ?, 'page', ?, ?)",
                            (recording_id, seq, encoded, row["review_revision"], operation_id, _now()))
            return result

    def review_events(self, recording_id):
        """События карточек записи из таблицы, по порядку записи."""
        return [_loads(row["event_json"]) for row in self.db.execute(
            "SELECT event_json FROM review_events WHERE recording_id=? ORDER BY seq", (recording_id,))]

    def review_event(self, recording_id, seq):
        """Событие карточки записи по номеру seq или None (связь показа с ответом, Р5)."""
        row = self.db.execute("SELECT event_json FROM review_events WHERE recording_id=? AND seq=?",
                              (recording_id, seq)).fetchone()
        return _loads(row["event_json"]) if row else None

    # Блок Р: функции строк ответов и решений (Р1); логика места (действующий ответ, расхождение, выбор) —
    # review_answers.place_answers (Р2+Р3).

    def workspace_id(self):
        """Код пространства по умолчанию (на обкатке оно одно — «Основное», создано вместе с базой)."""
        row = self.db.execute("SELECT workspace_id FROM workspaces ORDER BY created_at, rowid LIMIT 1").fetchone()
        if row is None:
            raise StorageError("workspace missing")
        return row["workspace_id"]

    def _next_review_seq(self, recording_id):
        """Следующий общий seq записи для ответов и решений; вызывать внутри транзакции записи."""
        return self.db.execute(
            "SELECT 1 + max(COALESCE((SELECT MAX(seq) FROM review_answers WHERE recording_id=?), 0), "
            "COALESCE((SELECT MAX(seq) FROM review_decisions WHERE recording_id=?), 0))",
            (recording_id, recording_id)).fetchone()[0]

    def _check_review_link(self, table, ident, recording_id, place_uid):
        """Ссылка на ответ или решение — строка той же записи и того же места (place_uid); иначе ValueError."""
        key = "answer_id" if table == "review_answers" else "decision_id"
        row = self.db.execute(f"SELECT recording_id, place_uid FROM {table} WHERE {key}=?", (ident,)).fetchone()
        if row is None or row["recording_id"] != recording_id or row["place_uid"] != place_uid:
            raise ValueError("review reference outside the place")

    def submit_review_answers(self, recording_id, request, operation_id, context, *, build=None):
        """Одна отправка ответов (план Р, 2.3): все строки — одной транзакцией и одной операцией review_answers, либо
        ни одной. Хэш повтора — по исходному запросу отправителя (SV-2): повтор с тем же operation_id и тем же
        запросом — прежний результат (даже если место с тех пор изменилось), с другим — Conflict.

        build(store) -> (строки, дополнение результата) — проверки по текущему снимку и ссылки (supersedes, выбор)
        вычисляются внутри транзакции BEGIN IMMEDIATE, после проверки повтора; без build request — уже готовые строки.
        Два ответа на одно место в одной отправке — отказ всей отправки. Вид автора — из контекста действия,
        участник (author_user_id) — только у человека. -> {"recording_id", "answer_ids", "seqs", ...}."""
        _uuid(recording_id)
        _uuid(operation_id)
        _context(context)
        if build is None and (not isinstance(request, list) or not request):
            raise ValueError("answers must be a non-empty list")
        digest = _hash({"recording_id": recording_id, "answers": request, "context": context})
        with self._transaction():
            replay = self._replay(operation_id, "review_answers", digest)
            if replay is not None:
                return replay
            self._check_context_refs(context)
            if not self.db.execute("SELECT 1 FROM recordings WHERE recording_id=?", (recording_id,)).fetchone():
                raise KeyError(recording_id)
            extra = {}
            answers = request
            if build is not None:
                answers, extra = build(self)
            rows = [_answer_row(item) for item in answers]
            if len({row["place_key"] for row in rows}) != len(rows):
                raise ValueError("two answers for one place in one submission")
            for row in rows:
                if row["chooses_answer_ids"] is not None and context["actor_kind"] != "human":
                    raise ValueError("only a human answer can choose")      # выбор при расхождении (план Р, раздел 3)
                for ident in [row["supersedes_answer_id"], row["confirms_answer_id"],
                              *(row["chooses_answer_ids"] or ())]:
                    if ident is not None:
                        self._check_review_link("review_answers", ident, recording_id, row["place_uid"])
                if row["show_seq"] is not None and not self.db.execute(
                        "SELECT 1 FROM review_events WHERE recording_id=? AND seq=?",
                        (recording_id, row["show_seq"])).fetchone():
                    raise ValueError("unknown show_seq")
            first = self._next_review_seq(recording_id)
            ids = [str(uuid.uuid4()) for _ in rows]
            seqs = list(range(first, first + len(rows)))
            result = {**(extra or {}), "recording_id": recording_id, "answer_ids": ids, "seqs": seqs}
            self._insert_operation(operation_id, "review_answers", digest, context, result)
            for ident, seq, row in zip(ids, seqs, rows):
                self._insert_answer(recording_id, ident, seq, row, operation_id, context)
            return result

    def _insert_answer(self, recording_id, ident, seq, row, operation_id, context):
        """Строка ответа (поля проверены _answer_row) внутри открытой транзакции; автор — из контекста операции."""
        chooses = row["chooses_answer_ids"]
        self.db.execute(
            "INSERT INTO review_answers (answer_id, workspace_id, recording_id, place_key, place_uid, "
            "pack_version, card_rev, card_fp, seq, payload, note, source, author_user_id, author_kind, state, "
            "reject_reason, supersedes_answer_id, chooses_answer_ids, confirms_answer_id, show_seq, "
            "operation_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ident, self.workspace_id(), recording_id, row["place_key"], row["place_uid"], row["pack_version"],
             row["card_rev"], row["card_fp"], seq, _json(row["payload"]), row["note"], row["source"],
             context["author_ref"]["user_id"] if context["actor_kind"] == "human" else None,
             context["actor_kind"], row["state"], row["reject_reason"],
             row["supersedes_answer_id"], None if chooses is None else _json(chooses),
             row["confirms_answer_id"], row["show_seq"], operation_id, _now()))

    def _withdraw_after_restore(self, recording_id, restored_review_revision, restored_review, operation_id, context):
        """Возврат версии (O373-1, O373-6): снимается всё, что дано или внесено после возвращаемой ревизии разбора, —
        ответы, записанные позже её операции (граница — порядок rowid таблицы operations: операция ответа позже
        операции, создавшей ревизию; операция вставляется первой в submit_review_answers, created_at — только
        отображение, системные часы на выбор не влияют), и ответы, на которые ссылаются решения более поздних
        ревизий (result_review_revision больше неё), кроме ответов решений, которые в ней в силе (restored_review —
        её снимок): они остаются внесёнными. Строки снятия пишутся в той же транзакции, по одной на место (код места
        и place_uid; payload kind «withdraw», answer_ids, причина «возврат версии»); ответы после возврата
        учитываются как обычно."""
        boundary = self.db.execute(
            "SELECT o.rowid FROM review_revisions r JOIN operations o ON o.operation_id=r.operation_id "
            "WHERE r.recording_id=? AND r.revision=?", (recording_id, restored_review_revision)).fetchone()[0]
        operation_rowids = {row["operation_id"]: row["rowid"] for row in self.db.execute(
            "SELECT rowid, operation_id FROM operations")}
        in_force = set((((restored_review.get("undo") or {}).get("review_pack") or {}).get("in_force") or {}).values())
        later, kept = set(), set()
        for d in self.review_decision_rows(recording_id):
            ids = {*d["answer_ids"], *([d["outcome"]["answer_id"]] if d["outcome"].get("answer_id") else [])}
            if d["decision_id"] in in_force:
                kept |= ids
            elif (d["result_review_revision"] or 0) > restored_review_revision:
                later |= ids
        rows = self.review_answer_rows(recording_id)
        gone = {ident for r in rows if r["payload"].get("kind") == WITHDRAW_KIND for ident in r["payload"]["answer_ids"]}
        places = {}
        for r in rows:
            if (r["state"] == "submitted" and r["answer_id"] not in gone | kept
                    and r["payload"].get("kind") != WITHDRAW_KIND
                    and ((operation_rowids.get(r["operation_id"]) or 0) > boundary
                         or r["answer_id"] in later)):
                places.setdefault((r["place_key"], r["place_uid"]), []).append(r)
        seq = self._next_review_seq(recording_id)
        for (key, uid), items in sorted(places.items()):
            last = items[-1]
            row = _answer_row({**{k: last[k] for k in ("place_key", "place_uid", "pack_version", "card_rev",
                                                       "card_fp")}, "source": "restore",
                               "payload": {"kind": WITHDRAW_KIND, "answer_ids": [r["answer_id"] for r in items],
                                           "reason": "возврат версии",
                                           "restored_from_revision": restored_review_revision}})
            self._insert_answer(recording_id, str(uuid.uuid5(uuid.UUID(operation_id), f"withdraw:{key}:{uid}")), seq,
                                row, operation_id, context)
            seq += 1

    def _insert_review_decision(self, recording_id, decision, operation_id):
        """Строка решения внутри уже открытой транзакции записи: «Применить», отмена, замена, «Не отменять»,
        подтверждение и возврат версии пишут её в той же транзакции, что и свою ревизию (план Р, 2.2; вызывающие — Р2+).
        Операция operation_id уже записана. decision_id — заданный вызывающим (черновик выделил его заранее, SV-5),
        без него — новый. -> {"decision_id", "seq"}."""
        if not self.db.in_transaction:
            raise StorageError("review decision must be written inside a transaction")
        _uuid(recording_id)
        _uuid(operation_id)
        decision = dict(decision)
        ident = decision.pop("decision_id", None) or str(uuid.uuid4())
        _uuid(ident)
        row = _decision_row(decision)
        for answer_id in row["answer_ids"]:
            self._check_review_link("review_answers", answer_id, recording_id, row["place_uid"])
        if row["supersedes_decision_id"] is not None:
            self._check_review_link("review_decisions", row["supersedes_decision_id"], recording_id, row["place_uid"])
        seq = self._next_review_seq(recording_id)
        self.db.execute(
            "INSERT INTO review_decisions (decision_id, workspace_id, recording_id, seq, place_key, place_uid, kind, "
            "answer_ids, outcome, undo_snapshot, operation_id, result_review_revision, restored_from_revision, "
            "supersedes_decision_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ident, self.workspace_id(), recording_id, seq, row["place_key"], row["place_uid"], row["kind"],
             _json(row["answer_ids"]), _json(row["outcome"]),
             None if row["undo_snapshot"] is None else _json(row["undo_snapshot"]), operation_id,
             row["result_review_revision"], row["restored_from_revision"], row["supersedes_decision_id"], _now()))
        return {"decision_id": ident, "seq": seq}

    def _review_rows_changed(self, recording_id, answer_rows, decisions):
        """Строки ответов и решений записи изменились после того, как документ подготовлен (вне транзакции)."""
        known = {row["answer_id"] for row in answer_rows}
        now = {row["answer_id"] for row in self.db.execute(
            "SELECT answer_id FROM review_answers WHERE recording_id=?", (recording_id,))}
        if now != known:
            return True
        for item in decisions:
            if self.db.execute("SELECT 1 FROM review_decisions WHERE decision_id=?",
                               (item["decision_id"],)).fetchone():
                return True
        return False

    def review_answer_rows(self, recording_id):
        """Строки ответов записи по общему seq; JSON-поля (payload, chooses_answer_ids) разобраны."""
        out = []
        for row in self.db.execute("SELECT * FROM review_answers WHERE recording_id=? ORDER BY seq", (recording_id,)):
            item = dict(row)
            item["payload"] = _loads(item["payload"])
            if item["chooses_answer_ids"] is not None:
                item["chooses_answer_ids"] = _loads(item["chooses_answer_ids"])
            out.append(item)
        return out

    def review_decision_rows(self, recording_id):
        """Строки решений записи по общему seq; JSON-поля (answer_ids, outcome, undo_snapshot) разобраны, author —
        контекст операции, записавшей решение (кто нажал «Применить», отменил, вернул версию)."""
        out = []
        for row in self.db.execute("SELECT d.*, o.context_json AS author FROM review_decisions d "
                                   "JOIN operations o USING(operation_id) WHERE d.recording_id=? ORDER BY d.seq",
                                   (recording_id,)):
            item = dict(row)
            for field in ("answer_ids", "outcome", "undo_snapshot", "author"):
                if item[field] is not None:
                    item[field] = _loads(item[field])
            out.append(item)
        return out

    def cloud_decision(self, scope, key):
        """Сохранённый ответ {scope, key, client, decision, basis, how, decided_at} или None."""
        if scope not in ("folder", "client") or not isinstance(key, str) or not key:
            raise ValueError("invalid cloud decision key")
        row = self.db.execute("SELECT scope, key, client, decision, basis, how, decided_at FROM cloud_decisions "
                              "WHERE scope=? AND key=?", (scope, key)).fetchone()
        return dict(row) if row is not None else None

    def record_cloud_decision(self, scope, key, client, basis, how):
        """Записать ответ человека «класть документы рядом» (повтор заменяет прежний). Таблица должна быть."""
        if scope not in ("folder", "client") or not isinstance(key, str) or not key:
            raise ValueError("invalid cloud decision key")
        if how not in ("dialog", "terminal", "screen"):
            raise ValueError("cloud decision must come from a human")
        with self._transaction():
            self.db.execute("INSERT OR REPLACE INTO cloud_decisions VALUES (?, ?, ?, 'files', ?, ?, ?)",
                            (scope, key, str(client or ""), str(basis or ""), how, _now()))

    def add_hypotheses(self, run_id, recording_id, sound_id, record, *, job_id=None, fmt="hyp-2"):
        """Записать гипотезы одного прогона расшифровки записи. Один раз: повтор run_id — Conflict.
        -> {"run_id", "recording_id", "size_bytes"}."""
        if not isinstance(run_id, str) or not HYPOTHESIS_RUN_RE.match(run_id):
            raise ValueError("invalid hypotheses run_id")
        _uuid(recording_id)
        if not isinstance(sound_id, str) or not HYPOTHESIS_SOUND_RE.match(sound_id):
            raise ValueError("invalid hypotheses sound_id")
        if not isinstance(record, dict):
            raise ValueError("hypotheses record must be an object")
        if job_id is not None and not isinstance(job_id, str):
            raise ValueError("job_id must be a string")
        # как прежний файл hyp-2: без сортировки ключей; NaN и бесконечность не запрещены
        encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        size = len(encoded.encode("utf-8"))
        with self._transaction():
            if self.db.execute("SELECT 1 FROM recordings WHERE recording_id=?", (recording_id,)).fetchone() is None:
                raise KeyError(recording_id)
            if self.db.execute("SELECT 1 FROM hypotheses WHERE run_id=?", (run_id,)).fetchone():
                raise Conflict("hypotheses run already stored")
            self.db.execute("INSERT INTO hypotheses VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (run_id, recording_id, sound_id, job_id, str(fmt), encoded, size, _now()))
        return {"run_id": run_id, "recording_id": recording_id, "size_bytes": size}

    @staticmethod
    def _hypotheses_where(recording_id=None, sound_id=None, created_before=None):
        clauses, params = [], []
        if recording_id is not None:
            _uuid(recording_id)
            clauses.append("recording_id=?")
            params.append(recording_id)
        if sound_id is not None:
            if not isinstance(sound_id, str) or not HYPOTHESIS_SOUND_RE.match(sound_id):
                raise ValueError("invalid hypotheses sound_id")
            clauses.append("sound_id=?")
            params.append(sound_id)
        if created_before is not None:
            clauses.append("created_at<?")
            params.append(created_before.astimezone(timezone.utc).isoformat())
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def hypotheses_summary(self, recording_id=None, sound_id=None, created_before=None):
        """Сколько гипотез подходит под отбор: {"runs", "recordings", "bytes"}. Та же выборка, что удаляет
        delete_hypotheses: человек видит ровно то, что удалится."""
        where, params = self._hypotheses_where(recording_id, sound_id, created_before)
        row = self.db.execute("SELECT count(*), count(DISTINCT recording_id), COALESCE(sum(size_bytes), 0) "
                              "FROM hypotheses" + where, params).fetchone()
        return {"runs": row[0], "recordings": row[1], "bytes": row[2]}

    def delete_hypotheses(self, recording_id=None, sound_id=None, created_before=None, with_recordings=False):
        """Удалить гипотезы по отбору (все, записи, звука, созданные раньше created_before) сразу и навсегда.
        -> сводка удалённого, как hypotheses_summary до удаления; with_recordings=True — (сводка, перечень записей
        как hypotheses_recordings до удаления, в той же транзакции)."""
        where, params = self._hypotheses_where(recording_id, sound_id, created_before)
        with self._transaction():
            summary = self.hypotheses_summary(recording_id, sound_id, created_before)
            listed = self.hypotheses_recordings(recording_id, sound_id, created_before) if with_recordings else None
            if summary["runs"]:
                self.db.execute("DELETE FROM hypotheses" + where, params)
        return (summary, listed) if with_recordings else summary

    _RECORDING_LABEL_SQL = (
        "r.location, t.list_summary, "
        "(SELECT o.created_at FROM transcript_revisions f JOIN operations o USING(operation_id) "
        " WHERE f.recording_id=r.recording_id ORDER BY f.revision LIMIT 1) AS processed_at ")
    _RECORDING_LABEL_JOIN = (
        "LEFT JOIN transcript_revisions t ON t.recording_id=r.recording_id AND t.revision=r.source_revision ")

    @staticmethod
    def _recording_label(row):
        summary = read_list_summary(row["list_summary"], "transcript")
        source = summary["name"]
        title = summary["title"] if summary["title"] and summary["title"].strip() else None
        return {"title": title,
                "file_name": source if source is not None else re.split(r"[\\/]", row["location"])[-1],
                "recorded_at": summary["recorded_at"],
                "processed_at": row["processed_at"]}

    def recording_label(self, recording_id):
        """Подпись записи для человека: {"title", "file_name", "recorded_at", "processed_at"} или None, если записи
        нет. file_name — только имя файла аудио, без папки; processed_at — время первой ревизии текста. Текст
        стенограммы и пути не отдаются."""
        _uuid(recording_id)
        row = self.db.execute("SELECT " + self._RECORDING_LABEL_SQL + "FROM recordings r " + self._RECORDING_LABEL_JOIN
                              + "WHERE r.recording_id=?", (recording_id,)).fetchone()
        return self._recording_label(row) if row is not None else None

    def hypotheses_recordings(self, recording_id=None, sound_id=None, created_before=None):
        """Записи, у которых есть гипотезы под отбор (та же выборка, что hypotheses_summary), с подписью
        recording_label: [{"recording_id", "runs", "bytes", "title", "file_name", "recorded_at", "processed_at"}]
        по времени обработки."""
        where, params = self._hypotheses_where(recording_id, sound_id, created_before)
        rows = self.db.execute(
            "SELECT h.recording_id, count(*) AS runs, COALESCE(sum(h.size_bytes), 0) AS bytes, "
            + self._RECORDING_LABEL_SQL + "FROM (SELECT * FROM hypotheses" + where + ") h "
            "JOIN recordings r ON r.recording_id=h.recording_id " + self._RECORDING_LABEL_JOIN
            + "GROUP BY h.recording_id ORDER BY processed_at, h.recording_id", params).fetchall()
        return [{"recording_id": row["recording_id"], "runs": row["runs"], "bytes": row["bytes"],
                 **self._recording_label(row)} for row in rows]

    def hypotheses_rows(self):
        """Все прогоны гипотез: [{"run_id", "recording_id", "sound_id", "record_json"}] по run_id (лаборатория)."""
        return [dict(row) for row in self.db.execute(
            "SELECT run_id, recording_id, sound_id, record_json FROM hypotheses ORDER BY run_id")]

    def save_conspect(self, recording_id, conspect_id, name, source_revision, expected_revision,
                      payload, json_bytes, md_bytes, json_relative, md_relative, root_id,
                      operation_id, context):
        """Сохранить ревизию конспекта и точные экспортные bytes одной транзакцией."""
        import documents
        _uuid(recording_id)
        _uuid(conspect_id)
        _uuid(root_id)
        _uuid(operation_id)
        _context(context)
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("invalid conspect name")
        if type(source_revision) is not int or source_revision < 1:
            raise ValueError("invalid source revision")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise ValueError("invalid expected conspect revision")
        if not isinstance(payload, dict):
            raise ValueError("conspect payload must be an object")
        _json(payload)
        if not isinstance(json_bytes, bytes) or not isinstance(md_bytes, bytes):
            raise ValueError("conspect exports must be bytes")
        try:
            export_payload = json.loads(json_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("invalid conspect JSON export") from exc
        if export_payload != payload:
            raise ValueError("conspect JSON export does not match payload")
        json_parts = documents.relative_parts(json_relative)
        md_parts = documents.relative_parts(md_relative)
        json_relative, md_relative = Path(*json_parts).as_posix(), Path(*md_parts).as_posix()
        if json_relative == md_relative:
            raise ValueError("conspect export paths must be distinct")
        params = {"recording_id": recording_id, "conspect_id": conspect_id, "name": name,
                  "source_revision": source_revision, "expected_revision": expected_revision,
                  "payload": payload, "json_hash": _hash_bytes(json_bytes), "md_hash": _hash_bytes(md_bytes),
                  "json_relative": json_relative, "md_relative": md_relative, "root_id": root_id,
                  "context": context}
        digest = _hash(params)
        encoded_payload = _encode_snapshot(payload)
        json_blob, md_blob = _pack(json_bytes), _pack(md_bytes)
        with self._transaction():
            replay = self._replay(operation_id, "conspect", digest)
            if replay is not None:
                return replay
            self._check_context_refs(context)
            self._check_document_conflict(recording_id)
            self._check_snapshot_refs(payload)
            source = self.db.execute("SELECT source_revision FROM recordings WHERE recording_id=?",
                                     (recording_id,)).fetchone()
            if source is None:
                raise KeyError(recording_id)
            if source["source_revision"] != source_revision:
                raise Conflict("stale conspect source revision")
            root = self.db.execute("SELECT path FROM allowed_roots WHERE root_id=?", (root_id,)).fetchone()
            if root is None:
                raise ValueError("unknown conspect root")
            existing = self.db.execute("SELECT * FROM conspects WHERE conspect_id=?",
                                       (conspect_id,)).fetchone()
            by_name = self.db.execute("SELECT conspect_id FROM conspects WHERE recording_id=? AND name=?",
                                      (recording_id, name)).fetchone()
            if existing is None:
                if by_name is not None or expected_revision is not None:
                    raise Conflict("conspect identity or expected revision mismatch")
                revision, parent = 1, None
            else:
                if existing["recording_id"] != recording_id or existing["name"] != name:
                    raise Conflict("conspect identity mismatch")
                if self.db.execute("SELECT 1 FROM conspect_outbox "
                                   "WHERE conspect_id=? AND state='conflict'", (conspect_id,)).fetchone():
                    raise Conflict("unresolved conspect conflict")
                if by_name is None or by_name["conspect_id"] != conspect_id:
                    raise Conflict("conspect name collision")
                if existing["current_revision"] != expected_revision:
                    raise Conflict("stale conspect revision")
                if existing["root_id"] != root_id or existing["json_relative"] != json_relative \
                        or existing["md_relative"] != md_relative:
                    raise Conflict("conspect targets are immutable")
                revision, parent = expected_revision + 1, expected_revision
            json_path = os.path.normcase(os.path.abspath(os.path.join(root["path"], json_relative)))
            md_path = os.path.normcase(os.path.abspath(os.path.join(root["path"], md_relative)))
            for kind, path in (("json", json_path), ("md", md_path)):
                if self.db.execute(
                        "SELECT 1 FROM file_locations WHERE canonical_path=? UNION ALL "
                        "SELECT 1 FROM conspect_file_locations WHERE canonical_path=? "
                        "AND NOT (conspect_id=? AND kind=?)",
                        (path, path, conspect_id, kind)).fetchone():
                    raise Conflict("conspect target collision")
            result = {"recording_id": recording_id, "conspect_id": conspect_id,
                      "conspect_revision": revision, "source_revision": source_revision}
            self._insert_operation(operation_id, "conspect", digest, context, result)
            if existing is None:
                self.db.execute("INSERT INTO conspects VALUES (?, ?, ?, ?, ?, ?, ?)",
                                (conspect_id, recording_id, name, root_id, json_relative, md_relative, revision))
            else:
                self.db.execute("UPDATE conspects SET current_revision=? WHERE conspect_id=?",
                                (revision, conspect_id))
            self.db.execute(
                "INSERT INTO conspect_revisions(conspect_id,recording_id,revision,parent_revision,"
                "source_revision,payload,payload_hash,json,md,json_hash,md_hash,operation_id,context_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (conspect_id, recording_id, revision, parent, source_revision, *encoded_payload,
                 json_blob, md_blob, params["json_hash"], params["md_hash"], operation_id,
                 _json(context), _now()))
            previous = {}
            if parent is not None:
                prior = self.get_conspect(conspect_id, parent)
                previous = {"json": prior["json_hash"], "md": prior["md_hash"]}
            for kind, relative, canonical in (("json", json_relative, json_path), ("md", md_relative, md_path)):
                self.db.execute(
                    "INSERT OR IGNORE INTO conspect_file_locations(root_id,relative_path,canonical_path,"
                    "conspect_id,kind) VALUES (?,?,?,?,?)",
                    (root_id, relative, canonical, conspect_id, kind))
                registered = self.db.execute(
                    "SELECT conspect_id,kind FROM conspect_file_locations WHERE root_id=? AND relative_path=?",
                    (root_id, relative)).fetchone()
                if registered is None or registered["conspect_id"] != conspect_id or registered["kind"] != kind:
                    raise Conflict("conspect target collision")
            self.db.execute("INSERT INTO conspect_outbox(conspect_id,revision,root_id,state,"
                            "expected_previous_hashes) VALUES (?,?,?,'pending',?)",
                            (conspect_id, revision, root_id, _json(previous)))
            return result

    def get_conspect(self, conspect_id, revision=None):
        _uuid(conspect_id)
        head = self.db.execute("SELECT * FROM conspects WHERE conspect_id=?", (conspect_id,)).fetchone()
        if head is None:
            raise KeyError(conspect_id)
        revision = head["current_revision"] if revision is None else revision
        blobs = ", ".join(f"{_bounded_blob(field)} AS {field}" for field in ("payload", "json", "md"))
        row = self.db.execute("SELECT conspect_id, recording_id, revision, parent_revision, source_revision, "
                              "payload_hash, json_hash, md_hash, operation_id, context_json, created_at, "
                              + blobs + " FROM conspect_revisions WHERE conspect_id=? AND revision=?",
                              (conspect_id, revision)).fetchone()
        if row is None:
            raise KeyError((conspect_id, revision))
        result = dict(row)
        if result["recording_id"] != head["recording_id"]:
            raise StorageError("conspect recording mismatch")
        result["payload"] = _decode_snapshot(result["payload"], result["payload_hash"])
        for field in ("json", "md"):
            result[field] = _unpack(result[field])
        if (_hash_bytes(result["json"]) != result["json_hash"] or
                _hash_bytes(result["md"]) != result["md_hash"]):
            raise StorageError("conspect export hash mismatch")
        if _loads(result["json"]) != result["payload"]:
            raise StorageError("conspect JSON and payload mismatch")
        result["context"] = _loads(result["context_json"])
        _context(result["context"])
        operation = self.db.execute("SELECT context_json FROM operations WHERE operation_id=?",
                                    (result["operation_id"],)).fetchone()
        if operation is None or _loads(operation["context_json"]) != result["context"]:
            raise StorageError("conspect context mismatch")
        return {**dict(head), **result}

    def list_conspects(self, recording_id):
        _uuid(recording_id)
        return [self.get_conspect(row["conspect_id"]) for row in self.db.execute(
            "SELECT conspect_id FROM conspects WHERE recording_id=? ORDER BY name", (recording_id,))]

    def save_document(self, recording_id, expected_versions, generated_at, operation_id, context,
                      *, annotation=KEEP_ANNOTATION, root_id=None):
        """Сохранить точные байты документа; публикация файлов здесь не выполняется."""
        import documents
        _uuid(recording_id)
        _uuid(operation_id)
        _context(context)
        if (not isinstance(expected_versions, dict) or
                set(expected_versions) != {"source_revision", "review_revision"} or
                any(type(v) is not int or v < 1 for v in expected_versions.values())):
            raise ValueError("expected source and review revisions required")
        if not isinstance(generated_at, str) or not generated_at:
            raise ValueError("generated_at required")
        if root_id is not None:
            _uuid(root_id)
        annotation_param = {"mode": "inherit"} if annotation is KEEP_ANNOTATION else {
            "mode": "replace", "value": annotation}
        digest = _hash({"recording_id": recording_id, "expected_versions": expected_versions,
                        "generated_at": generated_at, "context": context, "annotation": annotation_param,
                        "root_id": root_id})
        replay = self._replay(operation_id, "document", digest)
        if replay is not None:
            return replay
        source = self.get_revision(recording_id, "transcript", expected_versions["source_revision"])
        review = self.get_revision(recording_id, "review", expected_versions["review_revision"])
        if review["source_revision"] != source["revision"]:
            raise Conflict("document snapshot tuple is incompatible")
        latest = self.db.execute("SELECT COALESCE(MAX(document_revision), 0) FROM document_versions "
                                 "WHERE recording_id=?", (recording_id,)).fetchone()[0]
        revision = latest + 1
        if annotation is KEEP_ANNOTATION:
            annotation = (_loads(self.get_document(recording_id, latest)["json"])["annotation"]
                          if latest else None)
        origin = source
        while origin["restored_from"] is not None:
            origin = self.get_revision(recording_id, "transcript", origin["restored_from"])
        prepared = documents.prepare(recording_id, source["revision"], review["revision"], revision,
                                     source["payload"], review["payload"], source["context"],
                                     review["context"], generated_at,
                                     source_content_context=origin["context"], annotation=annotation,
                                     document_paths=(documents.current_paths_from_document(
                                         self.get_document(recording_id, latest), recording_id)
                                         if latest else None),
                                     review_rows={"answers": self.review_answer_rows(recording_id),
                                                  "decisions": self.review_decision_rows(recording_id)})
        blobs = tuple(_pack(prepared[field]) for field in DOCUMENT_BLOB_FIELDS)
        with self._transaction():
            replay = self._replay(operation_id, "document", digest)
            if replay is not None:
                return replay
            self._check_context_refs(context)
            self._check_document_conflict(recording_id)
            if annotation is not None:
                self._check_context_refs(annotation["context"], require_active=False)
                self.get_revision(recording_id, "transcript", annotation["source_revision"])
                self.get_revision(recording_id, "transcript", annotation["source_revision"])
            head = self.db.execute("SELECT source_revision, review_revision FROM recordings "
                                   "WHERE recording_id=?", (recording_id,)).fetchone()
            if head is None or dict(head) != expected_versions:
                raise Conflict("stale document snapshot")
            latest = self.db.execute("SELECT COALESCE(MAX(document_revision), 0) FROM document_versions "
                                     "WHERE recording_id=?", (recording_id,)).fetchone()[0]
            if latest + 1 != revision:
                raise Conflict("document revision changed")
            result = {"recording_id": recording_id, "document_revision": revision}
            self._insert_operation(operation_id, "document", digest, context, result)
            self._insert_document_version(recording_id, revision, source["revision"], review["revision"],
                                          blobs, prepared["hashes"], operation_id)
            if root_id is not None:
                if revision > 1:
                    previous = self.db.execute(
                        "SELECT root_id FROM document_outbox WHERE recording_id=? AND document_revision=?",
                        (recording_id, revision - 1)).fetchone()
                    if previous is None or previous["root_id"] != root_id:
                        raise Conflict("document generations require a single registered root")
                self._enqueue_document(recording_id, revision, root_id, prepared["hashes"], prepared["paths"])
            return result

    def get_document(self, recording_id, document_revision, *, fields=DOCUMENT_BLOB_FIELDS):
        """Прочитать и проверить выбранные исходные поля документа без нового рендера."""
        _uuid(recording_id)
        if type(document_revision) is not int or document_revision < 1:
            raise ValueError("invalid document revision")
        if not fields or not set(fields) <= set(DOCUMENT_BLOB_FIELDS):
            raise ValueError("invalid document fields")
        blobs = ", ".join(f"{_bounded_blob(field)} AS {field}" for field in fields)
        row = self.db.execute("SELECT recording_id, document_revision, source_revision, review_revision, "
                              "operation_id, hashes, " + blobs +
                              " FROM document_versions WHERE recording_id=? AND document_revision=?",
                              (recording_id, document_revision)).fetchone()
        if row is None:
            raise KeyError((recording_id, document_revision))
        result = dict(row)
        result["hashes"] = _loads(result["hashes"])
        if not isinstance(result["hashes"], dict) or result["hashes"].keys() != set(DOCUMENT_BLOB_FIELDS):
            raise StorageError("invalid document hashes")
        for field in fields:
            result[field] = _unpack(result[field])
            if hashlib.sha256(result[field]).hexdigest() != result["hashes"][field]:
                raise StorageError("document hash mismatch")
        return result

    def get_revision(self, recording_id, kind, revision):
        _uuid(recording_id)
        if kind not in ("transcript", "review") or type(revision) is not int or revision < 1:
            raise ValueError("invalid revision")
        table = "transcript_revisions" if kind == "transcript" else "review_revisions"
        source = "r.source_revision, " if kind == "review" else ""
        row = self.db.execute(f"SELECT r.recording_id, r.revision, r.parent_revision, {source}"
                              f"r.payload_hash, r.list_summary, r.operation_id, r.restored_from, "
                              f"{_bounded_blob('r.payload')} AS payload, o.context_json FROM {table} r "
                              "JOIN operations o ON o.operation_id=r.operation_id "
                              "WHERE r.recording_id=? AND r.revision=?", (recording_id, revision)).fetchone()
        if row is None:
            raise KeyError((recording_id, kind, revision))
        result = dict(row)
        result["payload"] = _decode_snapshot(result["payload"], result["payload_hash"])
        build_summary = _transcript_summary if kind == "transcript" else _review_summary
        _check_list_summary(result.pop("list_summary"), kind, build_summary(result["payload"]))
        result["context"] = _loads(result.pop("context_json"))
        return result

    def get_current(self, recording_id):
        """Прочитать согласованную пару текущих снимков в одной read-транзакции."""
        _uuid(recording_id)
        if self.db.in_transaction:
            raise Conflict("read requires its own transaction")
        try:
            self.db.execute("BEGIN")
        except sqlite3.OperationalError as exc:
            if _is_busy(exc):
                raise Busy("database is busy") from exc
            raise StorageError("cannot begin read transaction") from exc
        try:
            pair = self._current_pair(recording_id)
            self.db.execute("COMMIT")
            return pair
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def current_in_transaction(self, recording_id):
        """Текущая пара снимков внутри уже открытой транзакции записи (план Р, SV-2: проверки отправки ответов
        по текущему снимку — в той же транзакции, что запись строк)."""
        _uuid(recording_id)
        if not self.db.in_transaction:
            raise StorageError("read requires an open write transaction")
        return self._current_pair(recording_id)

    def _current_pair(self, recording_id):
        head = self.db.execute("SELECT source_revision, review_revision FROM recordings "
                               "WHERE recording_id=?", (recording_id,)).fetchone()
        if head is None:
            raise KeyError(recording_id)
        transcript = self.get_revision(recording_id, "transcript", head["source_revision"])
        review = self.get_revision(recording_id, "review", head["review_revision"])
        if review["source_revision"] != transcript["revision"]:
            raise StorageError("incompatible current snapshots")
        try:
            validate_pair(transcript["payload"], review["payload"])
        except ValueError as exc:
            raise StorageError(str(exc) if str(exc) == PRE_BLOCK_R_SNAPSHOT else "invalid stored snapshots") from exc
        return {"transcript": transcript, "review": review}

    def list_revisions(self, recording_id, kind):
        _uuid(recording_id)
        if kind not in ("transcript", "review"):
            raise ValueError("invalid revision kind")
        table = "transcript_revisions" if kind == "transcript" else "review_revisions"
        return [r[0] for r in self.db.execute(
            f"SELECT revision FROM {table} WHERE recording_id=? ORDER BY revision", (recording_id,))]
