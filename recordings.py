"""Runtime-фасад и адаптер между форматом приложения и SQLite-снимками.

Создание/открытие БД остаётся явным; этот модуль не выбирает backend сам.
"""

import copy
import contextvars
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import documents
import storage

_OPERATION_CONTEXT = contextvars.ContextVar("recording_operation_context", default=None)
_ANSWER_DRAFT = contextvars.ContextVar("recording_answer_draft", default=None)
# Runtime writers for SQLite-owned recordings share the facade below; legacy files remain separate.
SQLITE_RUNTIME_READY = True


def answer_draft_for(document_path):
    draft = _ANSWER_DRAFT.get()
    target = os.path.normcase(os.path.abspath(document_path))
    return draft if draft is not None and draft["path"] == target else None


@contextmanager
def answer_draft(document_path, data, state, context):
    if _ANSWER_DRAFT.get() is not None:
        raise RuntimeError("nested answer draft is not supported")
    draft = {"path": os.path.normcase(os.path.abspath(document_path)),
             "data": copy.deepcopy(data), "state": copy.deepcopy(state), "context": copy.deepcopy(context)}
    token = _ANSWER_DRAFT.set(draft)
    try:
        yield draft
    finally:
        _ANSWER_DRAFT.reset(token)


# Поля итога разбора в снимке (undo.review_pack, план Р, 2.2): ответы и решения — строки таблиц, здесь — только
# список решений этой линии состояний, решения в силе, уточнения последнего «Применить» и прослушанное.
_PACK_FIELDS = ("manifest", "decisions", "in_force", "outcome_details", "heard")


def _pack_from_state(state, previous=None):
    """undo.review_pack из состояния пакета: только итог снимка; производные поля (answers, applied_answers…)
    выводятся из строк при чтении и не пишутся."""
    previous = previous or {}
    pack = {"manifest": _stored_manifest(state.get("manifest"))}
    # итог снимка (план Р, 2.2); пустой — только если был: запись без решений не меняется от его появления
    for key, empty in (("decisions", list), ("in_force", dict)):
        if state.get(key) or key in previous:
            pack[key] = empty(state.get(key) or empty())
    if state.get("outcome_details"):          # уточнения последнего «Применить» к ответам (К-22)
        pack["outcome_details"] = copy.deepcopy(state["outcome_details"])
    # прослушанные отрезки записи (раздел 10): состояние без поля прежние не снимает
    heard = state.get("heard") if state.get("heard") is not None else previous.get("heard")
    if heard is not None:
        pack["heard"] = copy.deepcopy(heard)
    return pack


def _stored_manifest(manifest):
    """Манифест для снимка: история карточки хранит answer_id, ответ целиком подставляется при чтении."""
    manifest = copy.deepcopy(manifest)
    for item in (manifest or {}).get("items") or []:
        for row in item.get("history") or []:
            if row.get("answer_id"):
                row.pop("answer", None)
    return manifest


def merge_answer_draft(data, state):
    """Объединить подготовленную стенограмму и пакет ответов перед одним commit."""
    result = copy.deepcopy(data)
    result["question_version"] = state.get("version")
    manifest = state.get("manifest")
    result["questions"] = copy.deepcopy(manifest.get("items") or []) if manifest else []
    for field in ("answers", "conflicts", "rejected", "applications"):
        result.pop(field, None)
    undo = copy.deepcopy(result.get("undo") or {})
    undo["review_pack"] = _pack_from_state(state, undo.get("review_pack") or {})
    result["undo"] = undo
    # Как при записи в БД: исчезнувшие слова не остаются в карточках документа (manifest не трогаем).
    _prune_missing_word_ids(result, result)
    return result


def initialize_store(path=None, *, display_name=""):
    """Явно создать runtime-БД и первоначальную локальную identity без миграции."""
    if not isinstance(display_name, str):
        raise ValueError("display name must be text")
    if path is None:
        import paths
        path = paths.STATE_DB
    return storage.initialize(path, initial_display_name=display_name)


def open_store(path=None, readonly=False):
    """Открыть существующую runtime-БД; не создавать, мигрировать или инициализировать.

    readonly=True — соединение только для чтения (storage.open_store_readonly): для тех, кто базу не меняет.
    Главная база на запись открывается только после quick_check в этом процессе (БД-4(а), dbguard): провал —
    отказ dbguard.Damaged, чтение по-прежнему работает.
    """
    if path is None:
        import paths
        path = paths.STATE_DB
    if readonly:
        return storage.open_store_readonly(path)
    import dbguard
    dbguard.require_writable(path)
    return storage.open_store(path)


def document_backend_hint(document_path):
    """`passport.storage_backend` файла стенограммы (`sqlite` — выгрузка записи базы) или None."""
    try:
        payload = json.loads(Path(document_path).read_text(encoding="utf-8"))
        return (payload.get("passport") or {}).get("storage_backend")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        return None


LEGACY_FILES_HINT = "программа не читает старые файлы записей (прежний файловый режим) и не переносит их в базу"


def open_for_document(document_path, path=None, readonly=False):
    """Открыть Store записи, чей документ лежит по document_path.

    Записи хранятся только в базе (У-2б): базы нет или она не открывается — StorageError; путь не записан в
    базе — Conflict (для старой стенограммы — с подсказкой переадресации find_migrated). Файловой ветки нет."""
    if path is None:
        import paths
        path = paths.STATE_DB
    hint = document_backend_hint(document_path)
    if not Path(path).is_file():
        raise storage.StorageError("База SQLite для этой записи отсутствует. Проверьте базу командой `rt.py db-init`. "
                                   f"Учтите, что {LEGACY_FILES_HINT}.")
    store = open_store(path, readonly=readonly)
    try:
        binding = resolve_document(store, document_path)
        if binding is None:
            message = "SQLite document is not registered in the active store"
            if hint != "sqlite":
                # старая стенограмма файлового режима (М-2): подсказать перенесённую запись или причину, почему её
                # нет; запись по старому пути не подменяется — от пути зависят папка разбора и файлы рядом с аудио
                try:
                    message += "; " + find_migrated(store, document_path)["hint"]
                except (OSError, ValueError, KeyError, sqlite3.Error, storage.StorageError):
                    pass
            store.close()
            raise storage.Conflict(message)
        store.current_identity()  # fail closed for inactive/ambiguous restored stores
        return store, binding
    except BaseException:
        store.close()
        raise


def normalize_location(location):
    if not isinstance(location, (str, os.PathLike)) or not str(location):
        raise ValueError("recording location required")
    return os.path.normcase(os.path.abspath(Path(location).expanduser()))


def find_recordings(store, source_path):
    """Найти все tag одного исходника независимо от job."""
    location = normalize_location(source_path)
    return [dict(row) for row in store.db.execute(
        "SELECT recording_id, location, source_revision, review_revision FROM recordings "
        "WHERE location=? ORDER BY recording_id", (location,))]


# ---------- записи, перенесённые из старых файлов (П7; инструмент переноса удалён в У-1) ----------
# Связь записи со старой стенограммой — только `quality.migration` первой ревизии стенограммы: путь и SHA-256
# старого файла на момент переноса. Функции ниже только читают базу и старый файл.
def migration_info(store, recording_id):
    """`quality.migration` первой ревизии стенограммы записи или {} (запись не из переноса)."""
    try:
        first = store.get_revision(recording_id, "transcript", 1)["payload"]
    except (KeyError, ValueError, storage.StorageError):
        return {}
    migration = (first.get("quality") or {}).get("migration")
    return migration if isinstance(migration, dict) else {}


def migration_link(store, recording_id):
    """Сведения о старом файле записи (`path`, `sha256`, `size`) или {}."""
    link = migration_info(store, recording_id).get("source") or {}
    return link if isinstance(link, dict) and isinstance(link.get("path"), str) and link["path"] else {}


def same_location(a, b):
    """Compare paths according to the host platform."""
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def migrated_copies(store, legacy_path):
    """Записи базы, перенесённые из этого старого файла: [(recording_id, migration.source)]."""
    target = Path(legacy_path).resolve()
    out = []
    for (recording_id,) in store.db.execute("SELECT recording_id FROM recordings ORDER BY recording_id").fetchall():
        link = migration_link(store, recording_id)
        if link and same_location(Path(link["path"]).resolve(), target):
            out.append((recording_id, link))
    return out


def _legacy_file_facts(legacy_path):
    """(SHA-256 файла или None, если его нет; recording_id из файла или None)."""
    import hashlib
    p = Path(legacy_path)
    if not p.is_file():
        return None, None
    digest = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    try:
        old = json.loads(p.read_bytes().decode("utf-8-sig")).get("recording_id")
    except (OSError, UnicodeDecodeError, ValueError, AttributeError):
        old = None
    return digest.hexdigest(), old if isinstance(old, str) and old else None


RECORDING_REF = "recording:"


def _refs(copies):
    return ", ".join(RECORDING_REF + rid for rid, _link in copies)


_MIGRATION_HINTS = {
    "found": "эта стенограмма перенесена в базу: {refs} — используйте его",
    "not_migrated": "эта стенограмма не перенесена в базу; программа не читает старые файлы записей",
    "changed": "старый файл изменился после переноса в базу; запись в базе — {refs}; выберите её явно",
    "file_missing": "старого файла нет на диске; записи в базе по этому пути — {refs}; выберите запись явно",
    # файла нет и по его пути ничего не переносили: переносить нечего, но запись могли перенести из другой папки
    "not_found": "старого файла нет на диске и записей по этому пути в базе нет; если стенограмму перенесли "
                 "из другой папки, найдите запись в списке записей и укажите recording:<id>",
    "ambiguous": "по этому файлу в базе несколько записей — {refs}; выберите запись явно",
}


def find_migrated(store, legacy_path):
    """Единственная запись базы, перенесённая из этого старого файла, — только чтение.

    Сначала прежний `recording_id` из файла (перенос его сохраняет), иначе перебор записей по
    `quality.migration.source.path`. Подходит только запись с тем же SHA-256, что у файла сейчас.
    -> {"state": found | not_migrated | not_found | changed | file_missing | ambiguous, "recording_id" (для found),
        "candidates": [recording_id…] по пути, "hint": текст для человека}.
    """
    sha, old_id = _legacy_file_facts(legacy_path)
    copies = None
    if sha is not None and old_id:
        try:
            candidate = str(uuid.UUID(old_id))
        except ValueError:
            candidate = None
        link = migration_link(store, candidate) if candidate else {}
        if link and link.get("sha256") == sha and same_location(Path(link["path"]).resolve(),
                                                                Path(legacy_path).resolve()):
            copies = [(candidate, link)]
    if copies is None:
        copies = migrated_copies(store, legacy_path)
    if not copies:
        state, matching = ("not_found" if sha is None else "not_migrated"), []
    elif sha is None:
        state, matching = "file_missing", copies
    else:
        matching = [c for c in copies if c[1].get("sha256") == sha]
        state = {0: "changed", 1: "found"}.get(len(matching), "ambiguous")
    shown = matching if state in ("found", "ambiguous") else copies
    result = {"state": state, "candidates": [rid for rid, _link in copies],
              "hint": _MIGRATION_HINTS[state].format(refs=_refs(shown))}
    if state == "found":
        result["recording_id"] = matching[0][0]
        others = [c for c in copies if c[0] != result["recording_id"]]
        if others:
            result["hint"] += f"; другие перенесённые копии этого файла — {_refs(others)}"
    return result


def main_variant_of(store, recording_id):
    """ID основного варианта той же записи (то же аудио, `migration.variant.main`) или None."""
    row = store.db.execute("SELECT location FROM recordings WHERE recording_id=?", (recording_id,)).fetchone()
    if row is None:
        return None
    mains = [rid for (rid,) in store.db.execute(
        "SELECT recording_id FROM recordings WHERE location=? ORDER BY recording_id", (row[0],)).fetchall()
        if (migration_info(store, rid).get("variant") or {}).get("main")]
    return mains[0] if len(mains) == 1 else None


def document_binding(store, recording_id):
    """Вернуть зарегистрированные корень и текущие sidecar-цели записи."""
    row = store.db.execute(
        "SELECT o.root_id, r.path AS root_path, o.document_revision "
        "FROM document_outbox o JOIN allowed_roots r USING(root_id) "
        "WHERE o.recording_id=? ORDER BY o.document_revision DESC LIMIT 1",
        (recording_id,)).fetchone()
    if row is None:
        raise KeyError(recording_id)
    document = store.get_document(recording_id, row["document_revision"])
    return {"root_id": row["root_id"], "root": Path(row["root_path"]),
            "document_revision": row["document_revision"],
            "paths": documents.current_paths_from_document(document, recording_id)}


def recording_head(store, recording_id):
    """Текущие ревизии записи: строка (source_revision, review_revision) или None, если записи нет."""
    return store.db.execute("SELECT source_revision, review_revision FROM recordings WHERE recording_id=?",
                            (recording_id,)).fetchone()


def document_sync_state(store, recording_id, document_revision):
    """Состояние формирования файлов этой ревизии документа (очередь outbox): synced, pending…"""
    return store.db.execute(
        "SELECT state FROM document_outbox WHERE recording_id=? AND document_revision=?",
        (recording_id, document_revision)).fetchone()["state"]


def resolve_document(store, document_path):
    """Разрешить только зарегистрированный текущий JSON/MD/manifest, не угадывая по имени."""
    target = os.path.normcase(os.path.abspath(Path(document_path).expanduser()))
    rows = store.db.execute(
        "SELECT recording_id, kind, canonical_path FROM file_locations "
        "WHERE kind IN ('md','json','manifest') AND canonical_path=?",
        (target,)).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    binding = document_binding(store, row["recording_id"])
    expected = os.path.normcase(os.path.abspath(binding["root"] / binding["paths"][row["kind"]]))
    if expected != target:
        return None
    return {"recording_id": row["recording_id"], "kind": row["kind"], **binding}


def operation_context(store, actor_kind, user_id=None):
    """Захватить автора/инициатора из единственной активной локальной identity; user_id — участник действия
    человека (страница, голосовой разбор), без него — пользователь установки."""
    identity = store.current_identity()
    return store.capture_context(identity["installation_id"], actor_kind, user_id)


@contextmanager
def operation_scope(store, actor_kind, user_id=None):
    """Передать происхождение текущей операции вложенным transcript API."""
    key = os.path.normcase(str(store.path)) if store.path is not None else id(store)
    token = _OPERATION_CONTEXT.set((key, operation_context(store, actor_kind, user_id)))
    try:
        yield
    finally:
        _OPERATION_CONTEXT.reset(token)


@contextmanager
def operation_for_document(document_path, actor_kind, user_id=None):
    store, binding = open_for_document(document_path)
    try:
        with operation_scope(store, actor_kind, user_id):
            yield binding
    finally:
        store.close()


def current_operation_context(store):
    current = _OPERATION_CONTEXT.get()
    key = os.path.normcase(str(store.path)) if store.path is not None else id(store)
    if current is not None and current[0] == key:
        return current[1]
    return operation_context(store, "unknown")


def context_for_document(document_path):
    store, binding = open_for_document(document_path)
    try:
        return current_operation_context(store)
    finally:
        store.close()


def materialize_recording(store, recording_id):
    binding = document_binding(store, recording_id)
    return documents.materialize_pending(store, binding["root_id"], binding["root"], recording_id=recording_id)


def pack_rows(store, recording_id):
    """Сырое состояние пакета записи из открытой базы: итог снимка и строки ответов и решений (план Р). Поля прежнего
    вида выводит review_answers.pack_state (derive); внутри транзакции записи (SV-2) — чтение той же транзакцией."""
    current = (store.current_in_transaction(recording_id) if store.db.in_transaction
               else store.get_current(recording_id))
    review = current["review"]["payload"]
    pack = (review.get("undo") or {}).get("review_pack") or {}
    state = {
        "_expected_versions": {"source_revision": current["transcript"]["revision"],
                               "review_revision": current["review"]["revision"]},
        "version": review.get("question_version"),
        "manifest": copy.deepcopy(pack.get("manifest")),
        "decisions": list(pack.get("decisions") or []),
        "in_force": dict(pack.get("in_force") or {}),
        "interaction_events": store.review_events(recording_id),
        "_answer_rows": store.review_answer_rows(recording_id),
        "_decision_rows": store.review_decision_rows(recording_id),
    }
    # уточнения последнего «Применить» к ответам (К-22) — только если есть
    if pack.get("outcome_details"):
        state["outcome_details"] = copy.deepcopy(pack["outcome_details"])
    # прослушанные отрезки записи (раздел 10) — только если есть: без поля действует переход 10.6
    if pack.get("heard") is not None:
        state["heard"] = copy.deepcopy(pack["heard"])
    return state


# Поля состояния пакета, изменение которых не меняет документ: пишутся ревизией разбора без пересборки документа.
_EVENT_FIELDS = frozenset(("outcome_details", "heard"))
# События карточек пишет только append_review_event (таблица событий, Х1): запись состояния пакета их не трогает.
_INTERACTION_FIELDS = frozenset(("interaction_events",))


def review_events_backup_dir(store):
    """Папка резервов базы рядом с её файлом, в том числе для исправления привязок."""
    return Path(store.path).parent / "db-backups"


def _review_from_state(store, binding, state):
    """Снимок разбора из состояния пакета: (expected_versions, review, изменённые поля)."""
    current = store.get_current(binding["recording_id"])
    expected = state.get("_expected_versions")
    actual = {"source_revision": current["transcript"]["revision"],
              "review_revision": current["review"]["revision"]}
    if expected != actual:
        raise storage.Conflict("stale review pack state")
    review = copy.deepcopy(current["review"]["payload"])
    previous = copy.deepcopy((review.get("undo") or {}).get("review_pack") or {})
    review["question_version"] = state.get("version")
    if "manifest" in state:
        manifest = copy.deepcopy(state["manifest"])
        review["questions"] = copy.deepcopy(manifest.get("items") or []) if manifest else []
    _prune_missing_word_ids(current["transcript"]["payload"], review)
    undo = copy.deepcopy(review.get("undo") or {})
    pack = _pack_from_state(state, previous)
    undo["review_pack"] = pack
    review["undo"] = undo
    changed = {key for key in set(previous) | set(pack) if previous.get(key) != pack.get(key)}
    if review.get("question_version") != current["review"]["payload"].get("question_version"):
        changed.add("version")
    return expected, review, changed


def write_review_pack_state(document_path, state):
    """Сохранить ответный пакет в review-снимок и обновить пользовательский документ.

    События карточек (interaction_events) здесь не пишутся: их добавляет append_review_event (Х1)."""
    draft = answer_draft_for(document_path)
    if draft is not None:
        draft["state"] = copy.deepcopy(state)
        return {"draft": True}
    store, binding = open_for_document(document_path)
    try:
        expected, review, changed = _review_from_state(store, binding, state)
        context = current_operation_context(store)
        decisions = state.get("_new_decisions") or None
        if not changed and not decisions:
            return {"recording_id": binding["recording_id"], **expected, "unchanged": True}
        if changed and changed <= _EVENT_FIELDS and not decisions:
            result = store.commit_change(
                binding["recording_id"], expected, str(uuid.uuid4()), context, review=review)
            return result
        documents.guard_before_write(store, binding["recording_id"])
        result = store.commit_change_with_document(
            binding["recording_id"], expected, str(uuid.uuid4()), context, review=review, decisions=decisions,
            root_id=binding["root_id"], generated_at=datetime.now(timezone.utc).isoformat())
        state.pop("_new_decisions", None)
        completed = materialize_recording(store, binding["recording_id"])
        documents.require_written(store, binding["recording_id"], result["document_revision"], completed)
        return result
    finally:
        store.close()


def append_review_event(document_path, event, state=None, same=None):
    """Записать событие карточки в таблицу событий (Х1): без ревизии разбора и без пересборки документа.

    state — состояние пакета, когда событие меняет прослушанные отрезки (heard): тогда в той же транзакции
    пишется ревизия разбора. state=None — прослушанные отрезки не изменились. same — поля повтора
    (Store.append_review_event): повтор ничего не пишет и возвращает seq прежнего события."""
    if answer_draft_for(document_path) is not None:
        raise RuntimeError("card events are not written inside an answer draft")
    store, binding = open_for_document(document_path)
    try:
        recording_id = binding["recording_id"]
        context = current_operation_context(store)
        expected = review = None
        if state is not None:
            expected, review, changed = _review_from_state(store, binding, state)
            if not changed <= _EVENT_FIELDS:
                raise ValueError("card event may change only heard spans")
            if not changed:
                expected = review = None
        result = store.append_review_event(recording_id, event, str(uuid.uuid4()), context,
                                           expected_versions=expected, review=review, same=same)
        return {"stored": not result.get("duplicate"), **result}
    finally:
        store.close()


def save_conspect_files(document_path, files, *, create=False):
    """Зафиксировать пару файлов конспекта как ревизию SQLite-записи."""
    store, binding = open_for_document(document_path)
    try:
        json_entries = [(Path(path), value) for path, value in files
                        if Path(path).name.endswith(".conspect.json")]
        md_entries = [(Path(path), value) for path, value in files
                      if Path(path).name.endswith(".conspect.md")]
        if len(json_entries) != 1 or len(md_entries) != 1 or len(files) != 2:
            raise ValueError("SQLite conspect writes require one JSON/Markdown pair")
        json_path, json_bytes = json_entries[0]
        md_path, md_bytes = md_entries[0]
        try:
            payload = json.loads(json_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid conspect JSON") from exc
        recording_id = binding["recording_id"]
        if payload.get("recording_id") != recording_id:
            raise storage.Conflict("conspect belongs to another recording")
        name = payload.get("name")
        conspect_id = str(uuid.uuid5(uuid.UUID(recording_id), "conspect:" + str(name)))
        root = binding["root"]
        json_relative = json_path.resolve().relative_to(root).as_posix()
        md_relative = md_path.resolve().relative_to(root).as_posix()
        head = store.db.execute("SELECT current_revision FROM conspects WHERE conspect_id=?",
                                (conspect_id,)).fetchone()
        if create and head is not None:
            raise storage.Conflict("conspect already exists")
        expected_revision = head["current_revision"] if head else None
        current = store.get_current(recording_id)
        source_revision = payload.get("source_revision")
        if source_revision is None:
            source_revision = current["transcript"]["revision"]
            payload["source_revision"] = source_revision
            json_bytes = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
        result = store.save_conspect(
            recording_id, conspect_id, name, source_revision, expected_revision,
             payload, json_bytes, md_bytes, json_relative, md_relative, binding["root_id"],
             str(uuid.uuid4()), current_operation_context(store))
        completed = materialize_saved_conspect(store, recording_id, conspect_id)
        if (conspect_id, result["conspect_revision"]) not in completed:
            raise conspect_not_written(store, conspect_id, result["conspect_revision"])
        return result
    finally:
        store.close()


def conspect_for_document(document_path, name):
    """Прочитать authoritative conspect revision, не полагаясь на materialized JSON."""
    store, binding = open_for_document(document_path)
    try:
        for saved in store.list_conspects(binding["recording_id"]):
            if saved["name"] == name:
                return {
                    "recording_id": binding["recording_id"],
                    "conspect_id": saved["conspect_id"],
                    "revision": saved["current_revision"],
                    "source_revision": saved["source_revision"],
                    "payload": saved["payload"],
                    "json": saved["json"],
                    "md": saved["md"],
                    "json_hash": saved["json_hash"],
                    "md_hash": saved["md_hash"],
                }
        return None
    finally:
        store.close()


def materialize_conspects(store, recording_id, *, conspect_id=None, retry_revision=None, restore=False,
                          only_conspect=False):
    """Записать очередь свёрток записи. Повреждённая копия останавливает только свою свёртку.

    conspect_id — чья это операция: отказ бросается лишь за неё, без него — за любую свёртку записи.
    retry_revision — явный повтор для одной свёртки, включая проверку уже выгруженных файлов.
    restore — сформировать только текущую ревизию в новом корне; решение для старого корня к нему не относится.
    only_conspect — обрабатывать только conspect_id, не меняя обычную обработку его очереди.
    """
    import conspect
    if (restore or only_conspect) and conspect_id is None:
        raise ValueError("conspect-specific mode requires a conspect ID")
    binding = document_binding(store, recording_id)
    json_path = binding["root"] / binding["paths"]["json"]
    with conspect.write_lock(json_path):
        root = documents._authorized_root(store, binding["root_id"], binding["root"])
        with documents._file_lock(root):
            try:
                conspect.recover_pending(json_path)
            except OSError:
                raise       # файл занят или недоступен: журнал на месте, повтор попробует снова
            except Exception as ex:   # журнал есть, а восстановить по нему нельзя: правка файлов, битый или чужой журнал
                text = str(ex) if isinstance(ex, ValueError) and _JOURNAL_PHRASE in str(ex) else _JOURNAL_STOPPED
                raise JournalStop(text) from ex
            if retry_revision is not None:
                saved = store.get_conspect(conspect_id)
                if (saved["recording_id"], saved["root_id"], saved["revision"]) != (
                    recording_id, binding["root_id"], retry_revision
                ):
                    raise storage.Conflict("Папка или ревизия свёртки изменилась. Повторите выгрузку.")
            completed, damaged = _materialize_conspects_locked(
                store, recording_id,
                conspect_id if retry_revision is not None or restore or only_conspect else None, restore=restore)
            if (retry_revision is not None and conspect_id not in damaged
                    and conspect_unsynced(store, conspect_id, retry_revision, completed) is None):
                documents.publish_conspect_copy(root, [
                    (saved["json_relative"], saved["json"]), (saved["md_relative"], saved["md"])])
    for ident, exc in damaged.items():
        if conspect_id in (None, ident):
            raise exc
    return completed


_JOURNAL_PHRASE = "ручное восстановление"
_JOURNAL_STOPPED = "повреждён журнал конспекта; требуется " + _JOURNAL_PHRASE
RESTORE_PENDING_ERROR = "restore_pending"


def restore_pending_marker(operation_cutoff):
    """Маркер переназначенного корня с границей старых решений конфликтов."""
    return f"{RESTORE_PENDING_ERROR}:{int(operation_cutoff)}"


def _restore_pending_cutoff(error_code):
    prefix = RESTORE_PENDING_ERROR + ":"
    if not isinstance(error_code, str) or not error_code.startswith(prefix):
        return None
    try:
        return int(error_code[len(prefix):])
    except ValueError:
        return None


class JournalStop(ValueError):
    """Журнал свёртки есть и не восстановлен (`conspect.recover_pending` отказал): файлы менялись вне программы после
    сбоя либо журнал повреждён или чужой. Класс отличает такой отказ по происхождению, а не по тексту ошибки; это
    ValueError с прежней фразой «ручное восстановление», прежние вызывающие его не потеряют."""


def _is_journal_stop(ex):
    """Выгрузка остановлена журналом: программа не продолжает сама."""
    return isinstance(ex, JournalStop)


def conspect_export_failure(ex, saved=True):
    """Понятная ошибка вместо голого OSError или отказа журнала при выгрузке свёртки.

    Текст без путей к данным и без содержимого свёртки; исходная ошибка остаётся причиной (raise ... from ex).
    Два случая: журнал остановил выгрузку (выхода на экране нет) и обычный сбой записи (программа допишет файлы
    при следующей записи). saved — ревизия сохранена в базе этим же действием («Свёртка записана в базу»);
    иначе речь о файлах свёрток вообще, без утверждения о только что записанном."""
    head = ("Свёртка записана в базу, но её файлы не обновлены: " if saved
            else "Файлы свёрток не обновлены: ")
    lost = ("Ничего не потеряно: свёртка целиком хранится в базе. " if saved
            else "Ничего не потеряно: свёртки целиком хранятся в базе. ")
    if _is_journal_stop(ex):
        return documents.NotSynced(
            head + "после прерванной записи файлы свёртки были изменены вне программы (или повреждён "
            "журнал записи), и программа не продолжает сама, чтобы не затереть вашу правку. " + lost +
            "Сохраните свою правку отдельно (скопируйте файл свёртки в другое место) и не удаляйте файлы свёртки "
            "и файл с окончанием «.conspect.pending» рядом с записью. Повтор действия и sync_recording_documents "
            "здесь не помогут, и на экране конфликтов такого случая нет: нужно ручное восстановление файлов "
            "свёртки и журнала вне программы.", "stopped")
    return documents.NotSynced(
        head + "запись файлов не удалась (возможно, файл открыт в другой программе, защищён от записи "
        "или недоступен). " + lost +
        "Закройте программы, где открыты файлы записи, и повторите действие позже: программа допишет файлы "
        "при следующей записи (или запустите sync_recording_documents).", "error")


def materialize_saved_conspect(store, recording_id, conspect_id=None, *, saved=True):
    """materialize_conspects после фиксации ревизии в базе: сбой записи файлов — понятная ошибка программы.

    Превращаются только сбой файловой системы (OSError) и отказ журнала (JournalStop). Остальные ValueError
    (проверка корня, пути, данных) выдавать за сбой записи файла нельзя: они проходят прежним исключением.
    Ошибки до фиксации сюда не попадают. Ошибки программы со своим русским текстом проходят без изменений."""
    try:
        return materialize_conspects(store, recording_id, conspect_id=conspect_id)
    except (OSError, JournalStop) as ex:
        raise conspect_export_failure(ex, saved) from ex


def conspect_not_written(store, conspect_id, revision):
    """Ревизия в базе, а файлы не дописаны без исключения: исход словами (NotSynced), без совета «повторите»,
    когда повтор не поможет."""
    row = store.db.execute("SELECT state FROM conspect_outbox WHERE conspect_id=? AND revision=?",
                           (conspect_id, revision)).fetchone()
    if row is not None and row["state"] == "conflict":
        return documents.NotSynced(
            "Свёртка записана в базу, но её файлы не обновлены: файл свёртки изменили вне программы, и он остался "
            "как есть. Ничего не потеряно: свёртка целиком хранится в базе. "
            "Откройте экран конфликтов (rt.py screen) и решите, что делать с этим файлом; список конфликтов "
            "показывает и list_conspect_conflicts.", "changed")
    return documents.NotSynced(
        "Свёртка записана в базу, но её файлы не обновлены: программа допишет их при следующей записи. "
        "Повторите действие позже (или запустите sync_recording_documents).", "later")


def conspect_unsynced(store, conspect_id, revision, completed=()):
    """None — файлы ревизии свёртки записаны (этим вызовом или раньше), иначе NotSynced словами; как documents.unsynced."""
    if (conspect_id, revision) in completed:
        return None
    row = store.db.execute("SELECT state FROM conspect_outbox WHERE conspect_id=? AND revision=?",
                           (conspect_id, revision)).fetchone()
    if row is not None and row["state"] == "synced":
        return None
    return conspect_not_written(store, conspect_id, revision)


def refresh_conspects(store, recording_id, document_path):
    """Довести очередь и пересобрать только конспекты с устаревшей опорой."""
    import conspect
    if store.db.execute("SELECT 1 FROM conspects WHERE recording_id=? LIMIT 1", (recording_id,)).fetchone():
        materialize_saved_conspect(store, recording_id, saved=False)   # новой ревизии здесь нет: «записана» не говорим
    else:
        materialize_conspects(store, recording_id)      # свёрток нет: прежнее поведение, ошибки как были
    if store.db.execute(
            "SELECT 1 FROM conspect_outbox o JOIN conspects c USING(conspect_id) "
            "WHERE c.recording_id=? AND o.state!='synced' LIMIT 1", (recording_id,)).fetchone():
        raise storage.Conflict("conspect materialization is not synchronized")
    current = store.get_current(recording_id)
    source_revision, review_revision = current["transcript"]["revision"], current["review"]["revision"]
    report = {}
    for saved in store.list_conspects(recording_id):
        payload = saved["payload"]
        # Шапка («разобрано N из M», 7.6а) и цитаты свёртки «по одной» (quote_policy 1) зависят от разбора: любой
        # конспект устаревает и когда изменилась только ревизия разбора (место закрыто, слова те же).
        stale = (payload.get("assembly_revision") != source_revision
                 or payload.get("assembly_review_revision") != review_revision)
        if stale:
            report.update(conspect.rerender(document_path, saved["name"]))
    return report


def _materialize_conspects_locked(store, recording_id, only_conspect_id=None, *, restore=False):
    import conspect
    completed, damaged = [], {}
    rows = store.db.execute(
        "SELECT o.conspect_id, o.revision, o.root_id, o.expected_previous_hashes, o.error_code, "
        "r.path AS root_path, c.json_relative, c.md_relative, c.current_revision, "
        "(SELECT rp.error_code FROM conspect_outbox rp WHERE rp.conspect_id=o.conspect_id "
        "AND rp.root_id=o.root_id AND rp.state!='synced' AND rp.error_code LIKE 'restore_pending:%' "
        "ORDER BY rp.revision DESC LIMIT 1) AS restore_marker "
        "FROM conspect_outbox o JOIN conspects c USING(conspect_id) "
        "JOIN allowed_roots r USING(root_id) WHERE c.recording_id=? AND o.state='pending' AND (? IS NULL OR c.conspect_id=?) "
        "ORDER BY c.name, o.revision",
        (recording_id, only_conspect_id, only_conspect_id)).fetchall()
    for row in rows:
        restore_cutoff = _restore_pending_cutoff(row["error_code"])
        if restore_cutoff is None:
            restore_cutoff = _restore_pending_cutoff(row["restore_marker"])
        restore_retry = restore or restore_cutoff is not None
        if restore_retry and row["revision"] != row["current_revision"]:
            continue
        if row["conspect_id"] in damaged:
            continue    # следующая ревизия не обгоняет остановленную
        if store.db.execute(
                "SELECT 1 FROM conspect_outbox WHERE conspect_id=? AND revision<? AND state='conflict'",
                (row["conspect_id"], row["revision"])).fetchone():
            continue
        saved = store.get_conspect(row["conspect_id"], row["revision"])
        root = Path(row["root_path"])
        targets = {"json": (row["json_relative"], saved["json"], saved["json_hash"]),
                   "md": (row["md_relative"], saved["md"], saved["md_hash"])}
        # Предыдущая ревизия подтверждает файл лишь в прежнем корне. После переназначения
        # даже совпадающие байты в новом корне считаются внешним файлом.
        expected = {} if restore_retry else storage._loads(row["expected_previous_hashes"])
        conflicts = []
        overrides = []
        for kind, (relative, desired_bytes, desired_hash) in targets.items():
            target, exists = documents._read_only_target(root, relative)
            current_hash = documents._file_hash(target) if exists else None
            resolved = store.db.execute(
                "SELECT cc.observed_hash, cc.observed_size, cc.observed_bytes, op.rowid AS resolution_rowid "
                "FROM conspect_conflicts cc JOIN operations op ON op.operation_id=cc.resolution_operation_id "
                "WHERE cc.conspect_id=? AND cc.revision=? AND cc.kind=? AND cc.relative_path=? "
                "AND cc.resolution_operation_id IS NOT NULL ORDER BY cc.rowid DESC LIMIT 1",
                (row["conspect_id"], row["revision"], kind, relative)).fetchone()
            if resolved is not None and restore_cutoff is not None and resolved["resolution_rowid"] <= restore_cutoff:
                location = store.db.execute(
                    "SELECT confirmed_revision FROM conspect_file_locations WHERE conspect_id=? AND kind=?",
                    (row["conspect_id"], kind)).fetchone()
                if location is not None and location["confirmed_revision"] is None:
                    resolved = None
            verdict = documents.file_verdict(current_hash, desired_hash, expected.get(kind), resolved)
            if verdict == "gone_after_confirmation":
                raise storage.Conflict("external conspect file disappeared after confirmation")
            if verdict == "external":    # правки ищутся по всем файлам свёртки сразу, копии решений — после них
                conflicts.append(documents._FileConflict(kind, target))
            overrides.append((resolved, current_hash, desired_hash, relative))
        if conflicts:
            with store._transaction():
                store.db.execute("UPDATE conspect_outbox SET state='conflict', error_code=? "
                                 "WHERE conspect_id=? AND revision=?",
                                 (row["error_code"] if restore_retry else "external_edit",
                                  row["conspect_id"], row["revision"]))
                for conflict in conflicts:
                    relative = targets[conflict.kind][0]
                    store.db.execute(
                        "INSERT INTO conspect_conflicts VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                        (str(uuid.uuid4()), row["conspect_id"], row["revision"], conflict.kind,
                         relative, conflict.content, conflict.digest, conflict.size))
                    store.db.execute("UPDATE conspect_file_locations SET conflict=1 "
                                     "WHERE conspect_id=? AND kind=?", (row["conspect_id"], conflict.kind))
            continue
        # Проверять только запись, которая действительно состоится, а не открытые конфликты
        # или исторические решения. Защита общая для экрана, MCP и синхронизации.
        try:
            for resolved, current_hash, desired_hash, relative in overrides:
                documents._check_override_copy(resolved, current_hash, desired_hash, relative)
        except documents.DamagedCopy as exc:
            damaged[row["conspect_id"]] = exc
            continue
        paths = {kind: root / relative for kind, (relative, _, _) in targets.items()}
        conspect._write_files_raw(
            Path(document_binding(store, recording_id)["root"] /
                 document_binding(store, recording_id)["paths"]["json"]),
            [(paths["json"], saved["json"]), (paths["md"], saved["md"])])
        with store._transaction():
            for kind, (_, _, desired_hash) in targets.items():
                store.db.execute(
                    "UPDATE conspect_file_locations SET confirmed_revision=?, confirmed_hash=?, "
                    "generation=?, conflict=0 WHERE conspect_id=? AND kind=?",
                    (row["revision"], desired_hash, row["revision"], row["conspect_id"], kind))
            store.db.execute("UPDATE conspect_outbox SET state='synced', attempts=attempts+1, "
                             "error_code=NULL WHERE conspect_id=? AND revision=?",
                             (row["conspect_id"], row["revision"]))
            if restore_retry:
                store.db.execute(
                    "UPDATE conspect_outbox SET state='synced', error_code=NULL "
                    "WHERE conspect_id=? AND revision<? AND state='pending'",
                    (row["conspect_id"], row["revision"]))
        completed.append((row["conspect_id"], row["revision"]))
    return completed, damaged


def transcript_document(payload):
    """Восстановить поля стенограммы, отдельно сохранённые в quality.runtime."""
    transcript = dict(payload)
    quality = transcript.get("quality")
    if isinstance(quality, dict) and "runtime" in quality:
        quality = dict(quality)
        runtime = quality.pop("runtime")
        transcript["quality"] = quality
        if isinstance(runtime, dict):
            transcript.update(runtime)
    return transcript


def audio_file(store, recording_id):
    """Полный путь к аудио записи по её месту аудио или None (в снимке хранится только имя файла)."""
    audio = store.db.execute(
        "SELECT r.audio_relative, a.path, a.path_spelling FROM recordings r "
        "JOIN audio_places a ON a.place_id=r.audio_root_id "
        "WHERE r.recording_id=? AND (SELECT locked FROM restore_guard WHERE id=1)=0", (recording_id,)).fetchone()
    if audio is None:
        return None
    if os.path.normcase(audio["path_spelling"]) != audio["path"]:
        raise storage.StorageError("audio place path spelling does not match registered path")
    return str(Path(audio["path_spelling"]).joinpath(*documents.relative_parts(audio["audio_relative"])))


def load_recording(store, recording_id):
    """Прочитать текущую согласованную пару и ссылки документов без job-файла."""
    current = store.get_current(recording_id)
    transcript = transcript_document(copy.deepcopy(current["transcript"]["payload"]))
    review = copy.deepcopy(current["review"]["payload"])
    data = {**transcript, **review,
            "recording_id": recording_id,
            "source_revision": current["transcript"]["revision"],
            "review_revision": current["review"]["revision"]}
    audio = audio_file(store, recording_id)
    if audio is not None:
        data["file"] = audio
    binding = document_binding(store, recording_id)
    data.update(document_revision=binding["document_revision"],
                document_sync=document_sync_state(store, recording_id, binding["document_revision"]),
                json=str(binding["root"] / binding["paths"]["json"]),
                markdown=str(binding["root"] / binding["paths"]["md"]),
                manifest=str(binding["root"] / binding["paths"]["manifest"]))
    return data


_WORKER_FIELDS = frozenset({
    "file", "duration", "title", "recorded_at", "recorded_timezone", "container", "codec",
    "audio_sha256", "audio_available", "speakers", "speaker_names", "vocab_suggestions",
    "names_source", "names_confirmed", "segments", "quality", "edits",
    "review", "review_done", "questions", "undo", "question_version", "speaker_labels",
    "speaker_naming", "timing", "_timing", "group", "no_profile",
})
_TRANSCRIPT_FIELDS = (
    "file", "duration", "title", "recorded_at", "recorded_timezone",
    "container", "codec", "audio_sha256", "audio_available", "speakers",
    "speaker_names", "names_source", "names_confirmed", "segments",
    "quality", "edits", "vocab_suggestions", "speaker_naming",
)
_REVIEW_FIELDS = (
    "review", "review_done", "questions", "undo", "question_version",
)
_RUNTIME_METADATA = ("speaker_labels", "timing", "_timing", "group", "no_profile")


def document_layout(source_path, tag=""):
    """Рассчитать sidecar и привычные имена без создания каталогов."""
    source = Path(source_path).expanduser()
    if not isinstance(tag, str):
        raise ValueError("tag must be text")
    safe_tag = "".join(char for char in tag if char.isalnum() or char in "-_")
    basename = source.stem + (("." + safe_tag) if safe_tag else "")
    root = source.parent / (source.stem + ".rus-transcriber")
    return {"root": root, "paths": documents.paths_for_basename(basename)}


def prepare_new_layout(store, root_path, document_paths):
    """Зарегистрировать корень и отказать коллизии до запуска тяжёлого worker."""
    root = documents.checked_root(root_path)
    if not isinstance(document_paths, dict) or set(document_paths) != {"md", "json", "manifest"}:
        raise ValueError("invalid document paths")
    normalized = {}
    for kind, relative in document_paths.items():
        parts = documents.relative_parts(relative)
        normalized[kind] = Path(*parts).as_posix()
    if len(set(normalized.values())) != 3:
        raise ValueError("document paths must be distinct")
    root_id = store.get_or_register_root(root)
    for relative in normalized.values():
        target, exists = documents._read_only_target(root, relative)
        canonical = os.path.normcase(os.path.abspath(target))
        if store.db.execute("SELECT 1 FROM file_locations WHERE canonical_path=?", (canonical,)).fetchone():
            raise storage.Conflict("file target already registered")
        if store.db.execute("SELECT 1 FROM conspect_file_locations WHERE canonical_path=?", (canonical,)).fetchone():
            raise storage.Conflict("file target collides with conspect")
        if exists:
            raise FileExistsError(target)
    return root_id, normalized


def snapshots_from_worker(data, recording_id=None):
    """Проверить и разделить результат worker без молчаливой потери полей.

    Runtime-only metadata не становится частью открытого документа: оно сохраняется
    под quality.runtime в снимке. Доменное содержимое и review остаются раздельными.
    """
    if not isinstance(data, dict):
        raise ValueError("worker result must be an object")
    unknown = set(data) - _WORKER_FIELDS
    if unknown:
        raise ValueError("unsupported worker fields: " + ", ".join(sorted(unknown)))

    value = copy.deepcopy(data)
    recording_id = recording_id or str(uuid.uuid4())
    storage._uuid(recording_id)
    transcript = {key: value[key] for key in _TRANSCRIPT_FIELDS if key in value}
    quality = transcript.setdefault("quality", {})
    if not isinstance(quality, dict):
        raise ValueError("worker quality must be an object")
    runtime = {key: value[key] for key in _RUNTIME_METADATA if key in value}
    if runtime:
        quality["runtime"] = runtime

    _ensure_ids(transcript, recording_id)
    review = {key: value[key] for key in _REVIEW_FIELDS if key in value}
    review.setdefault("review", [])
    storage.validate_pair(transcript, review)
    return recording_id, transcript, review


def commit_worker_result(store, data, location, root_id, context, *,
                         recording_id, operation_id, generated_at, document_paths=None, portable_audio=False):
    """Атомарно сохранить новую пару снимков и поставить документы в outbox.

    Store, корень и контекст должны быть подготовлены вызывающим слоем явно.
    Публикация файлов выполняется отдельно через documents.materialize_pending.
    """
    recording_id, transcript, review = snapshots_from_worker(data, recording_id)
    audio_path = Path(location).resolve() if portable_audio else None
    if audio_path is not None:
        transcript["file"] = audio_path.name
    result = store.create_recording_with_document(
        recording_id, normalize_location(location), transcript, review, operation_id, context,
        root_id=root_id, generated_at=generated_at, document_paths=document_paths,
        audio_path=audio_path,
    )
    return {"recording_id": recording_id, **result}


def commit_recording_data(store, recording_id, data, expected_versions, operation_id=None,
                          context=None, root_id=None, generated_at=None, precommit=None, decisions=None):
    """Сохранить изменённое transcript/review-представление через storage. decisions — строки решений черновика
    «Применить» (план Р, SV-5): пишутся в той же транзакции, что стенограмма, итог и постановка документа."""
    if not isinstance(data, dict) or data.get("recording_id") != recording_id:
        raise ValueError("recording identity mismatch")
    if (not isinstance(expected_versions, dict)
            or set(expected_versions) != {"source_revision", "review_revision"}
            or data.get("source_revision") != expected_versions["source_revision"]
            or data.get("review_revision") != expected_versions["review_revision"]):
        raise storage.Conflict("stale recording snapshot")
    candidate = copy.deepcopy(data)
    _prune_missing_word_ids(candidate, candidate)
    for key in ("recording_id", "source_revision", "review_revision", "document_revision",
                "document_sync", "json", "markdown", "manifest"):
        candidate.pop(key, None)
    _, transcript, review = snapshots_from_worker(candidate, recording_id)
    current = store.get_current(recording_id)
    audio = store.db.execute("SELECT audio_relative FROM recordings WHERE recording_id=?", (recording_id,)).fetchone()
    if audio is not None and audio["audio_relative"] is not None:
        transcript["file"] = Path(audio["audio_relative"]).name
    transcript_changed = transcript != current["transcript"]["payload"]
    review_changed = review != current["review"]["payload"]
    if not transcript_changed and not review_changed and not decisions:
        if (current["transcript"]["revision"] != expected_versions["source_revision"] or
                current["review"]["revision"] != expected_versions["review_revision"]):
            raise storage.Conflict("stale recording snapshot")
        binding = document_binding(store, recording_id)
        return {"recording_id": recording_id, **expected_versions,
                "document_revision": binding["document_revision"],
                "document_sync": document_sync_state(store, recording_id, binding["document_revision"]),
                "unchanged": True}
    binding = document_binding(store, recording_id)
    operation_id = operation_id or str(uuid.uuid4())
    context = context or current_operation_context(store)
    root_id = root_id or binding["root_id"]
    generated_at = generated_at or datetime.now(timezone.utc).isoformat()
    documents.guard_before_write(store, recording_id)     # ручная правка файла: до записи в базу, вне транзакции
    # Изменение source всегда получает новый согласованный review-снимок.
    with store._transaction():
        if precommit is not None:
            precommit(store)
        return store.commit_change_with_document(
            recording_id, expected_versions, operation_id, context,
            transcript=transcript if transcript_changed else None,
            review=review if (review_changed or transcript_changed or decisions) else None,
            decisions=decisions or None, root_id=root_id, generated_at=generated_at)


def _prune_missing_word_ids(transcript, review):
    """Убрать только исчезнувшие ссылки из производных списков разбора."""
    ids = {word.get("word_id") for segment in transcript.get("segments") or []
           for word in segment.get("words") or [] if word.get("word_id")}
    for field in ("review", "questions"):
        for item in review.get(field) or []:
            refs = item.get("word_ids")
            if isinstance(refs, list):
                remaining = [ident for ident in refs if ident in ids]
                if remaining:
                    item["word_ids"] = remaining
                else:
                    item.pop("word_ids", None)


def _ensure_ids(transcript, recording_id):
    segments = transcript.get("segments", [])
    if not isinstance(segments, list):
        raise ValueError("worker segments must be a list")
    seen_segments = set()
    seen_words = set()
    namespace = uuid.UUID(recording_id)
    for segment_index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            raise ValueError("worker segment must be an object")
        ident = segment.get("segment_id")
        if not isinstance(ident, str) or not ident or ident in seen_segments:
            ident = str(uuid.uuid5(namespace, f"segment:{segment_index}"))
            segment["segment_id"] = ident
        seen_segments.add(ident)
        words = segment.get("words", [])
        if not isinstance(words, list):
            raise ValueError("worker words must be a list")
        for word_index, word in enumerate(words):
            if not isinstance(word, dict):
                raise ValueError("worker word must be an object")
            ident = word.get("word_id")
            if not isinstance(ident, str) or not ident or ident in seen_words:
                ident = str(uuid.uuid5(namespace, f"word:{segment_index}:{word_index}"))
                word["word_id"] = ident
            seen_words.add(ident)


# --- База записей установки (шаг «База записей» install.ps1, `rt.py db-init`) ---
# Явная операция, которую запускает человек (установщиком или командой); сервер и обычные инструменты базу
# по-прежнему не создают. Это не перенос: создаётся пустая база, файлы записей не читаются и не меняются.


def _config_readable():
    """config.json нет или он читается как словарь; иначе дописывание выбора стёрло бы остальные настройки."""
    import paths
    p = Path(paths.CONFIG_FILE)
    if not p.exists():
        return True
    try:
        return isinstance(json.loads(p.read_text(encoding="utf-8-sig")), dict)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False


def prepare_installation_store(check_only=False, *, new_display_name=None):
    """Базы нет — создать её штатно и выбрать `sqlite`; база есть — не трогать, только выбрать `sqlite`.

    new_display_name — явное создание из MCP: имя нового пользователя, существующая база не принимается.

    Выбран `sqlite`, а базы нет — отказ (`ok=False`): это потеря базы, пустая скрыла бы её.

    Существующая база открывается только чтением и проверяется (схема, единственная активная установка);
    не открывается — `ok=False`, ничего не чинится и не создаётся. Ключ `case`: `created` — база создана и
    выбрана; `selected` — база была, выбрано хранение в ней; `ready` — база была и уже выбрана; `error` —
    база записей не готова (установщик: код 2), причина в `message`. check_only=True — только сказать,
    что было бы сделано; базу (основной файл и -wal) и настройки не меняет — живое чтение может оставить пустой
    -wal и -shm.
    """
    import paths
    import settings
    db = Path(paths.STATE_DB)
    result = {"database": str(db), "check_only": bool(check_only), "changed": []}

    def done(case, ok, message):
        result.update(case=case, ok=ok, message=message, recording_backend="sqlite")
        return result

    def failed(what, ex):
        return done("error", False, f"База записей не готова: {what} ({type(ex).__name__}: {ex}).")

    if not _config_readable():
        return done("error", False, f"База записей не готова: {paths.CONFIG_FILE} не читается. Исправьте файл (в нём и "
                    "выбор теста скорости) и запустите `rt.py db-init` снова. Ничего не изменено.")
    # Историческое имя ключа: значение sqlite означает, что база уже создавалась.
    selected = settings.load_overrides().get("recording_backend") == "sqlite"
    created = False
    if db.exists():
        if new_display_name is not None:
            return failed("база уже существует", FileExistsError(db))
        try:
            store = open_store(db, readonly=True)
            try:
                store.current_identity()
            finally:
                store.close()
        except (OSError, ValueError, sqlite3.Error, storage.StorageError) as ex:
            return failed(f"{db} не открывается; база не изменена, новая не создана", ex)
        if selected:
            return done("ready", True, f"База записей есть: {db}. Записи хранятся в базе.")
        if check_only:
            return done("selected", True, f"База записей есть: {db}; будет выбрано хранение в ней.")
    else:
        if selected:                      # программа уже на базе, а файла нет — признак потери, не новая установка
            return done("error", False, f"База записей не найдена ({db}), хотя программа переключена на неё. "
                        "Восстановите базу из резерва (`rt.py db-restore`). Новая пустая база не создаётся, "
                        "чтобы не скрыть потерю; настройки не изменены.")
        if check_only:
            return done("created", True, f"Будет создана база записей: {db}. Примечание: {LEGACY_FILES_HINT}.")
        try:
            store = initialize_store(db, display_name="" if new_display_name is None else new_display_name)
            try:
                if new_display_name is not None:
                    result["identity"] = store.current_identity()
            finally:
                store.close()
        except (OSError, ValueError, sqlite3.Error, storage.StorageError) as ex:
            return failed(f"не удалось создать {db}", ex)
        result["changed"].append("state.sqlite3")
        created = True
    try:
        if not SQLITE_RUNTIME_READY:
            raise RuntimeError("SQLite backend is unavailable until all recording writers are routed")
        # Исторический ключ означает, что база уже создавалась, и записывается только здесь.
        settings.update(explicit=("recording_backend",), recording_backend="sqlite")
    except (OSError, ValueError, RuntimeError, sqlite3.Error, storage.StorageError) as ex:
        return failed(f"база {db} есть, но выбрать её не удалось; запустите `rt.py db-init` снова", ex)
    result["changed"].append("config.json")
    if created:
        return done("created", True, f"База записей создана: {db}. Записи будут храниться в базе. "
                    f"Примечание: {LEGACY_FILES_HINT}.")
    return done("selected", True, f"База записей есть: {db}. Выбрано хранение записей в ней; база не изменена.")
