"""Конфликты внешней правки, резерв базы, результаты записи и подтверждение ответов. Перенесено из core.py
без смены логики (разрезка core.py, перенос 3).

Прежние имена `core.X` работают: core.py в конце файла переотдаёт их отсюда. Всё, что раздел берёт из core.py вне
своего раздела (`CoreError` и др.), берётся как `core.X` в момент вызова, а не копируется. Функции и константа раздела,
которые тесты подменяют через core (`_anchors`, `_program_version`, `CONFLICT_DIFF_WORK`), и внутри раздела
вызываются как `core.X`: так подмена действует и на внутренние вызовы. Статус задач (`live`, `status`, `job_json`
и др.) остался в core.py. `import core` — последняя строка файла (круговой импорт: core.py в конце загружает этот
модуль). Проверяет tests/test_core_split.py.
"""
import bisect
import collections
import difflib
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


CONFLICT_SCOPES = ("document", "conspect")
CONFLICT_PREVIEW_CHARS = 20000        # знаков копии в предпросмотре
CONFLICT_SHOWN_LINES, CONFLICT_SHOWN_CHARS = 200, 500   # строк различий и знаков в строке на показ
CONFLICT_DIFF_CELLS = 90000    # сколько пар строк сравнивать точно на одном участке; для большего ищутся опоры
CONFLICT_DIFF_WORK = 2000000   # бюджет уточнения сверх первичного поиска опор, пропорционального входу

_KNOWN_CONFLICTS = {
    "stale revisions": "Запись изменилась после показа. Обновите её и повторите действие.",
    "unresolved document conflict": "Сначала решите конфликт внешней правки документа.",
    "unresolved conspect conflict": "Сначала решите конфликт внешней правки свёртки.",
    "conflict already resolved": "Этот конфликт уже решён. Обновите список.",
    "restored copy is inactive": "Восстановленная копия базы не активирована.",
    "restore copy requires explicit rebind": "Восстановленная копия требует явного подключения папок.",
    "external file too large to preserve; manual resolution required":
        "Файл слишком велик для сохранения копии: нужен отдельный ручной разбор.",
    "external conspect file disappeared after confirmation":
        "Файл свёртки пропал с прежнего места после того, как вы подтвердили решение по конфликту, и программа "
        "его не записала. Откройте экран конфликтов (rt.py screen): у этого решённого конфликта скачайте "
        "сохранённую копию («Скачать мою правку»), переименуйте её в имя пропавшего файла, положите в папку "
        "записи и нажмите «Повторить».",
    "external document disappeared after confirmation":
        "Файл документа записи пропал с прежнего места после того, как вы подтвердили решение по конфликту, и "
        "программа его не записала. Откройте экран конфликтов (rt.py screen): у этого решённого конфликта скачайте "
        "сохранённую копию («Скачать мою правку»), переименуйте её в имя пропавшего файла, положите в папку "
        "записи и нажмите «Повторить».",
}


def say_error(ex):
    """Текст отказа для человека и агента: известные английские коды хранилища переведены, остальное как было.

    Русские исходы записи (documents.NotWritten, documents.NotSynced) уже со словами и идут без изменений."""
    import storage
    if isinstance(ex, storage.Conflict):
        return _KNOWN_CONFLICTS.get(str(ex), str(ex))
    return str(ex)


def explain_error(ex):
    """Русское пояснение сбоя хранилища или базы для экрана; неизвестный сбой — с исходной причиной."""
    import storage
    text = str(ex)
    low = text.lower()
    if isinstance(ex, storage.Busy) or (isinstance(ex, sqlite3.OperationalError)
                                       and ("locked" in low or "busy" in low)):
        return "База записей сейчас занята другой операцией. Подождите немного и повторите."
    if isinstance(ex, storage.Conflict):
        known = _KNOWN_CONFLICTS
        return known.get(text, text if re.search("[А-Яа-яЁё]", text)
                         else f"Действие не выполнено: состояние записи не позволяет его выполнить (причина: {text}).")
    if isinstance(ex, storage.StorageError) and re.search("[А-Яа-яЁё]", text):
        return text    # собственный отказ программы уже по-русски: прежний текст, не «ошибка базы»
    if "cannot open database" in low or "unable to open database" in low:
        return ("Не удалось открыть базу записей: проверьте, что папка данных на месте и база не занята другой "
                f"программой (причина: {text}).")
    if "database is busy" in low:
        return "База записей сейчас занята другой операцией. Подождите немного и повторите."
    if "hash mismatch" in low:
        return ("Контрольная сумма сохранённых данных не совпала: строка в базе повреждена "
                f"(причина: {text}). Такие данные программа не использует.")
    if isinstance(ex, (sqlite3.Error, storage.StorageError)):
        return f"Ошибка базы записей (причина: {text})."
    if isinstance(ex, OSError):
        return f"Не удалось обратиться к файлу или папке (причина: {text})."
    return f"Непредвиденная ошибка программы (причина: {text})."


def _real_case(path, cache):
    """Путь для показа: на Windows восстанавливает регистр, на POSIX сохраняет записанный путь.

    Что не нашлось на диске, остаётся как есть."""
    path = Path(path)
    if os.name != "nt":
        return path
    parts = path.parts
    if not path.is_absolute() or len(parts) < 2:
        return path
    current, shown = Path(parts[0]), [parts[0][:1].upper() + parts[0][1:]]
    for number, part in enumerate(parts[1:]):
        if current not in cache:
            try:
                names = os.listdir(current)
            except OSError:
                names = []
            folded = {}
            for name in names:              # при нескольких совпадениях — первое, как раньше при переборе
                folded.setdefault(name.casefold(), name)
            cache[current] = (set(names), folded)
        exact, folded = cache[current]
        found = part if part in exact else folded.get(part.casefold())
        if found is None:
            shown.extend(parts[1 + number:])
            break
        shown.append(found)
        current = current / found
    return Path(*shown)


_CONFLICT_COLUMNS = ("f.kind, f.relative_path, f.observed_bytes IS NOT NULL AS preserved, f.observed_hash, "
                     "f.observed_size, f.resolution_operation_id IS NOT NULL AS resolved, f.rowid AS seq, "
                     "o.root_id, (SELECT path FROM allowed_roots WHERE root_id=o.root_id) AS root_path, "
                     "rec.location")
_CONFLICT_SQL = {
    "document": ("SELECT f.conflict_id, f.recording_id, f.document_revision AS revision, NULL AS conspect_id, "
                 "NULL AS name, " + _CONFLICT_COLUMNS + " FROM document_conflicts f "
                 "JOIN document_outbox o ON o.recording_id=f.recording_id "
                 "AND o.document_revision=f.document_revision "
                 "JOIN recordings rec ON rec.recording_id=f.recording_id"),
    "conspect": ("SELECT f.conflict_id, c.recording_id, f.revision, f.conspect_id, c.name, "
                 + _CONFLICT_COLUMNS + " FROM conspect_conflicts f "
                 "JOIN conspects c ON c.conspect_id=f.conspect_id "
                 "JOIN conspect_outbox o ON o.conspect_id=f.conspect_id AND o.revision=f.revision "
                 "JOIN recordings rec ON rec.recording_id=c.recording_id")}


def _conflict_rows(store, scope, where="", args=()):
    """Конфликты одной области без самих байт: при просмотре списка копии не читаются."""
    rows = []
    for found in store.db.execute(_CONFLICT_SQL[scope] + where + " ORDER BY f.rowid", args):
        row = dict(found, scope=scope, preserved=bool(found["preserved"]), resolved=bool(found["resolved"]))
        row["object"] = (scope, row["conspect_id"] or row["recording_id"])
        rows.append(row)
    return rows


def _conflict_row(store, recording_id, conflict_id, scope):
    import storage
    storage._uuid(recording_id)
    storage._uuid(conflict_id)
    if scope not in CONFLICT_SCOPES:
        raise core.CoreError("Неизвестный вид конфликта.")
    rows = _conflict_rows(store, scope, " WHERE f.conflict_id=?", (conflict_id,))
    if not rows or rows[0]["recording_id"] != recording_id:
        raise core.CoreError("Конфликт не найден для этой записи.")
    return rows[0]


def _observed_bytes(store, row):
    """Сохранённая копия человека целиком или None, если файл был слишком велик."""
    import documents
    found = store.db.execute(f"SELECT observed_bytes FROM {row['scope']}_conflicts WHERE conflict_id=?",
                             (row["conflict_id"],)).fetchone()[0]
    if found is None:
        return None
    found = bytes(found)
    if len(found) != row["observed_size"] or documents._digest(found) != row["observed_hash"]:
        raise core.CoreError("Сохранённая копия повреждена: её размер или контрольная сумма не совпали.")
    return found


def _program_version(store, row):
    """Последняя версия программы для файлов объекта конфликта: (ревизия, {вид файла: байты})."""
    import storage
    try:
        if row["scope"] == "document":
            revision = store.db.execute("SELECT max(document_revision) FROM document_versions WHERE recording_id=?",
                                        (row["recording_id"],)).fetchone()[0]
            saved = store.get_document(row["recording_id"], revision)
            return revision, {kind: bytes(saved[kind]) for kind in ("md", "json", "manifest")}
        saved = store.get_conspect(row["conspect_id"])
        return saved["revision"], {kind: bytes(saved[kind]) for kind in ("md", "json")}
    except storage.Busy as ex:
        raise core.CoreError(explain_error(ex)) from ex
    except sqlite3.Error as ex:
        raise core.CoreError(explain_error(ex)) from ex
    except (storage.StorageError, ValueError, KeyError, TypeError) as ex:
        raise core.CoreError("Сохранённая версия программы для этого файла повреждена или не читается "
                        f"(причина: {ex}): заменять файл нечем. Копию вашей правки можно скачать.") from ex


def _file_at(store, row, relative):
    """Файл на диске без записи и без создания папок: (missing|unavailable|ok, sha256 или None)."""
    import documents
    import storage
    try:
        root = documents._authorized_root(store, row["root_id"], row["root_path"])
        path, exists = documents._read_only_target(root, relative)
        return ("ok", documents._file_digest(path)[0]) if exists else ("missing", None)
    except FileNotFoundError:
        return "missing", None
    except (OSError, ValueError, storage.StorageError):
        return "unavailable", None


def _queue_unfinished(store, row):
    """Есть ли у объекта конфликта запись файлов, которую программа не довела до конца."""
    table, column = (("document_outbox", "recording_id") if row["scope"] == "document"
                     else ("conspect_outbox", "conspect_id"))
    return store.db.execute(f"SELECT 1 FROM {table} WHERE {column}=? AND state!='synced'",
                            (row["object"][1],)).fetchone() is not None


def _shown_file(row, cache):
    """Полный путь файла для показа: в регистре, в каком он лежит на диске."""
    return _real_case(Path(row["root_path"]) / row["relative_path"], cache)


def _copy_name(row):
    """Имя, под которым скачивается копия человека."""
    path = Path(row["relative_path"])
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", f"{path.stem} (моя правка){path.suffix}")


def _missing_text(row, then):
    """Файла нет: что сделать, чтобы он появился на месте, и под каким именем."""
    name = Path(row["relative_path"]).name
    folder = _shown_file(row, {}).parent
    return (f"Файла «{name}» на прежнем месте нет. Скачайте копию («Скачать мою правку»: она сохранится как "
            f"«{_copy_name(row)}»), переименуйте её в «{name}» и положите в папку {folder}, {then}")


def _same_object(row, rows, cache):
    """Конфликты того же объекта; rows группируются один раз на построение списка."""
    key = ("same_object", row["object"])
    if key not in cache:
        for other in rows:
            cache.setdefault(("same_object", other["object"]), []).append(other)
    return cache[key]


def _listed_program_version(store, row, cache):
    """Версия программы для списка: (ревизия, {вид файла: хэш}); читается один раз на объект, ошибка
    запоминается так же, как успех. Кеш держит только хэши, не содержимое: построение списка не копит
    файлы всех объектов в памяти. Замена файла и запись по-прежнему читают версию заново (_program_version)."""
    import documents
    key = ("program", row["object"])
    if key not in cache:
        try:
            revision, files = core._program_version(store, row)
            cache[key] = ((revision, {kind: documents._digest(data) for kind, data in files.items()}), None)
        except core.CoreError as ex:
            cache[key] = (None, ex)
    found, error = cache[key]
    if error is not None:
        raise error
    return found


def _conflict_item(store, row, rows, cache):
    """Строка общего списка; rows — все конфликты той же области. Повреждённая строка не роняет список.
    cache живёт одно построение списка: в нём регистр путей, группы объектов и версии программы."""
    import storage
    item = {"conflict_id": row["conflict_id"], "scope": row["scope"], "recording_id": row["recording_id"],
            "title": _real_case(row["location"], cache).name, "name": row["name"], "kind": row["kind"],
            "relative_path": row["relative_path"], "file": str(_shown_file(row, cache)),
            "observed_size": row["observed_size"], "preserved": row["preserved"], "status": "open",
            "can_replace": False, "can_retry": False, "problem": None,
            "copy_problem": None, "next_effect": None, "next_step": None}
    try:
        same_object = _same_object(row, rows, cache)
        status = "resolved" if row["resolved"] else "open"
        last_of_file = row["seq"] == max(other["seq"] for other in same_object
                                         if other["relative_path"] == row["relative_path"])
        equal_to_program = False
        if not row["resolved"] and not row["kind"].startswith("archive_"):
            program = _listed_program_version(store, row, cache)[1]   # повреждена — строка «повреждена»
            if not row["preserved"]:    # копии нет: конфликт закрывается, только если файл уже равен версии программы
                equal_to_program = _file_at(store, row, row["relative_path"])[1] == program.get(row["kind"])
        if row["resolved"] and last_of_file and _queue_unfinished(store, row):
            program = _listed_program_version(store, row, cache)[1].get(row["kind"])
            if program is not None and _file_at(store, row, row["relative_path"])[1] != program:
                status = "not_written"
        item.update(status=status,
                    can_replace=status == "open" and (row["preserved"] or equal_to_program)
                    and not row["kind"].startswith("archive_"),
                    can_retry=status == "not_written" and not any(not other["resolved"] for other in same_object))
        if status in ("open", "not_written"):    # у истории копии не читаются: их проверит скачивание
            item["copy_problem"] = _copy_problem(store, row)
            if item["copy_problem"]:
                item["can_replace"] = False
        if status == "not_written":
            item["next_effect"], item["next_step"] = _next_step(store, row, same_object, item["copy_problem"])
    except (core.CoreError, storage.StorageError, sqlite3.Error, ValueError, KeyError, TypeError, OSError) as ex:
        item.update(status="damaged", can_replace=False, can_retry=False,
                    problem=str(ex) if isinstance(ex, core.CoreError) else
                    "Эту строку не удалось проверить, замена и повтор для неё выключены. " + explain_error(ex))
    return item


def list_all_conflicts():
    """Открытые и решённые конфликты всей базы для экрана; ничего не пишет и не требует запроса."""
    import paths
    import recordings
    if not Path(paths.STATE_DB).is_file():
        reason = ("Базы записей ещё нет: конфликтов нет, показывать нечего. Записи прежнего файлового режима "
                  "здесь не видны: " + recordings.LEGACY_FILES_HINT + ".")
        return {"available": False, "items": [], "reason": reason, "backend": "sqlite"}
    store = recordings.open_store()
    try:
        store.current_identity()
        by_scope = {scope: _conflict_rows(store, scope) for scope in CONFLICT_SCOPES}
        cache = {}
        return {"available": True, "reason": None, "backend": "sqlite",
                "items": [_conflict_item(store, row, rows, cache) for rows in by_scope.values() for row in rows]}
    finally:
        store.close()


def _refusal(row, state):
    """Почему заменять нельзя (None — можно)."""
    if row["resolved"]:
        return "Этот конфликт уже решён: заменять нечего. Копию можно скачать."
    if row["kind"].startswith("archive_"):
        return ("Это архивная копия прежней версии: программа записывает её один раз и не меняет, поэтому "
                "заменить её здесь нельзя. Свою версию можно скачать. Решить такой конфликт на этом экране нельзя.")
    if not row["preserved"] and state != "program":
        return ("Файл больше 8 МиБ, поэтому программа не сохранила его копию и не заменяет его: он остаётся "
                "на диске как есть. Заменить его здесь нельзя. Когда файл снова станет равен версии программы "
                "(её копия в истории записи), здесь можно будет закрыть конфликт: файл при этом не изменится.")
    if state == "missing":
        return _missing_text(row, "обновите список, и замена станет доступна.")
    if state == "unavailable":
        return ("Файл сейчас нельзя прочитать: он занят другой программой, недоступен или на его месте папка "
                "либо ссылка. Освободите его и обновите список.")
    return None


def _also_replaced(store, row, program):
    """Другие файлы объекта, которые это подтверждение запишет заново по прежнему решению:
    они равны решённой копии и не равны версии программы."""
    import documents
    decided = {}
    for other in _conflict_rows(store, row["scope"]):
        if (other["object"] == row["object"] and other["revision"] == row["revision"] and other["resolved"]
                and other["kind"] != row["kind"] and other["kind"] in program):
            decided[other["kind"]] = other    # последнее решение вида: так выбирает и запись файлов
    found = []
    for kind, other in decided.items():
        state, digest = _file_at(store, other, other["relative_path"])
        if (state == "ok" and digest == other["observed_hash"] and digest != documents._digest(program[kind])
                and not _copy_problem(store, other)):
            found.append(other["relative_path"])
    return sorted(found)


def _waits_for(row, rows):
    """Другие открытые конфликты того же объекта: пока они есть, подтверждение файл не меняет."""
    return sorted({Path(other["relative_path"]).name for other in rows
                   if other["object"] == row["object"] and other["conflict_id"] != row["conflict_id"]
                   and not other["resolved"]})


def _copy_problem(store, row):
    """Почему сохранённая копия непригодна; None — цела или её не сохраняли."""
    if not row["preserved"]:
        return None
    try:
        _observed_bytes(store, row)
    except core.CoreError as ex:
        return str(ex)
    return None


def _set_stops(store, row, rows, program, row_state):
    """Файлы с принятым решением, на которых запись встанет, не дойдя до файла row: (все такие, из них изменённые).

    Каждый сверяется тем же правилом, что и при записи (`documents.file_verdict`): изменён после решения — запись
    откроет по нему новый конфликт; повреждена копия решения — встанет без конфликта. row_state — состояние файла row.
    Порядок отказов документа — `documents.stopped_by`: файл раньше row останавливает запись всегда, позже — только
    если row не изменён после решения (изменённый row даёт новый конфликт раньше). У свёртки правки ищутся по всем
    файлам сразу, порядка нет. Файл, исчезнувший после решения, здесь не назван (как и раньше)."""
    import documents
    decided = {}
    for other in rows:
        if (other["object"] != row["object"] or not other["resolved"] or other["revision"] > row["revision"]
                or other["kind"] not in program):
            continue
        same_file = (other["revision"], other["relative_path"]) == (row["revision"], row["relative_path"])
        if same_file and not row["resolved"]:
            continue    # новое решение заменит прежнее решение по этому же файлу
        decided[(other["revision"], other["relative_path"])] = other
    table, column, revision = (("document_outbox", "recording_id", "document_revision") if row["scope"] == "document"
                               else ("conspect_outbox", "conspect_id", "revision"))
    found = []    # (решение, изменён ли файл после решения)
    own = (row["revision"], row["relative_path"])
    for other in decided.values():
        state, digest = _file_at(store, other, other["relative_path"])
        program_hash = documents._digest(program[other["kind"]])
        if state != "ok" or digest == program_hash:
            continue
        if not store.db.execute(f"SELECT 1 FROM {table} WHERE {column}=? AND {revision}=? AND state!='synced'",
                                (row["object"][1], other["revision"])).fetchone():
            continue
        if digest == other["observed_hash"]:    # принятые байты: встанет, только если копия решения повреждена
            if _copy_problem(store, other):
                found.append((other, False))
        elif ((other["revision"], other["relative_path"]) != own    # свой файл: его состояние — row_state
              and documents.file_verdict(digest, program_hash, None, other) == "external"):
            found.append((other, True))
    if row["scope"] == "document":
        verdicts = {other["kind"]: "external" if changed else "damaged_copy" for other, changed in found
                    if other["revision"] == row["revision"] and (other["revision"], other["relative_path"]) != own}
        verdicts[row["kind"]] = "accepted" if row_state == "same" else "refused"
        allowed = set(documents.stopped_by(verdicts, row["kind"]))
        found = [(other, changed) for other, changed in found
                 if other["revision"] != row["revision"] or (other["revision"], other["relative_path"]) == own
                 or other["kind"] in allowed]
    return (sorted({Path(other["relative_path"]).name for other, _ in found}),
            sorted({Path(other["relative_path"]).name for other, changed in found if changed}))


def _stops_words(stops, changed):
    """Чем остановится запись, словами: повреждённые копии и файлы, изменённые после решения."""
    damaged = [name for name in stops if name not in changed]
    parts = []
    if damaged:
        parts.append("повреждённая копия файла " + ", ".join(f"«{name}»" for name in damaged))
    if changed:
        parts.append("файл " + ", ".join(f"«{name}»" for name in changed) + ": его изменили после принятого решения, "
                     "и программа покажет по нему новый конфликт")
    return "; ".join(parts)


def _effect(row, state, waits, stops):
    """Что случится с файлом при записи по решению:
    replace — заменён; close — уже равен версии программы; recopy — изменён, будет новый конфликт;
    wait — ждёт другого конфликта; stopped — сейчас записать нельзя."""
    if state == "program":
        return "close"
    if waits:
        return "wait"
    if state in ("missing", "unavailable"):
        return "stopped"
    if state == "changed" and (row["scope"] == "conspect" or not stops):
        return "recopy"    # у свёртки внешние правки ищутся раньше проверки копий
    return "stopped" if stops else "replace"


def replacement_effect(recording_id, conflict_id, kind):
    """Для окна MCP: что произойдёт после «Да»; если заменять нельзя — отказ до окна. Ничего не записывает."""
    import recordings
    store = recordings.open_store()
    try:
        store.current_identity()
        row = _conflict_row(store, recording_id, conflict_id, kind)
        problem = _copy_problem(store, row)
        if problem:
            raise core.CoreError(problem + " Заменить такой файл нельзя: нужен отдельный ручной разбор.")
        if _file_at(store, row, row["relative_path"])[0] == "missing":
            raise core.CoreError(_missing_text(row, "затем повторите."))
        facts = _conflict_facts(store, row)
        if not facts["can_replace"]:
            raise core.CoreError(facts["reason"])
        blocked = bool(_unresolvable_wait(store, row, _conflict_rows(store, kind)))
        return {"effect": facts["effect"], "waits": facts["waits_for"], "stops": facts["stops_for"],
                "stops_changed": facts["stops_changed"],
                "changed": facts["file_state"] == "changed", "blocked": blocked}
    finally:
        store.close()


def _conflict_facts(store, row):
    """Что известно о конфликте без чтения текста: файл, версия программы, можно ли заменить, снимок."""
    import documents
    archive = row["kind"].startswith("archive_")
    revision, program, problem = None, None, None
    if not archive:
        try:
            revision, program = core._program_version(store, row)
        except core.CoreError as ex:
            problem = str(ex)
    program_hash = None if program is None else documents._digest(program[row["kind"]])
    found, digest = _file_at(store, row, row["relative_path"])
    state = (found if found != "ok" else "program" if digest == program_hash
             else "same" if digest == row["observed_hash"] else "changed")
    reason = _refusal(row, state) or problem
    also = [] if reason else _also_replaced(store, row, program)
    rows = [] if reason else _conflict_rows(store, row["scope"])
    waits = [] if reason else _waits_for(row, rows)
    stops, changed = ([], []) if reason else _set_stops(store, row, rows, program, state)
    return {"program": None if program is None else program[row["kind"]], "file_state": state,
            "also_replaces": also, "waits_for": waits, "stops_for": stops, "stops_changed": changed,
            "effect": None if reason else _effect(row, state, waits, stops), "can_replace": reason is None, "reason": reason,
            "snapshot": None if reason else {
                "scope": row["scope"], "recording_id": row["recording_id"], "conflict_id": row["conflict_id"],
                "observed_hash": row["observed_hash"], "program_revision": revision,
                "program_hash": program_hash, "also_replaces": also, "waits_for": waits,
                "stops_for": stops}}    # причины остановки в снимок не входят: состав снимка прежний


def _lines(text):
    """Строки по CRLF, CR, LF (не str.splitlines: она прячет U+2028 и разрыв страницы)."""
    found = re.split(r"\r\n|\r|\n", text)
    return found[:-1] if found[-1] == "" else found


def _decode_copy(data):
    """Текст копии для сравнения: (текст, кодировка, точно ли). Кодировку без признака не угадываем."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), "utf-16", True
        except UnicodeDecodeError:
            pass
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="surrogateescape"), "unknown", False
    if "\x00" in text:    # нулевые знаки в тексте — признак UTF-16 без метки: кодировку не угадываем
        return text, "unknown", False
    return text, "utf-8", True


def _show_text(text):
    """Текст для показа: недекодируемые байты и нулевые знаки — знаком замены."""
    return re.sub("[\udc80-\udcff\x00]", "�", text)


def _anchors(a, b):
    """Строки, которые встречаются по одному разу и в a, и в b, в одном порядке: опоры сравнения."""
    count_a, count_b = collections.Counter(a), collections.Counter(b)
    place = {line: j for j, line in enumerate(b) if count_b[line] == 1}
    pairs = [(i, place[line]) for i, line in enumerate(a) if count_a[line] == 1 and line in place]
    tails, ends, back = [], [], []
    for k, (_, j) in enumerate(pairs):
        at = bisect.bisect_left(tails, j)
        back.append(ends[at - 1] if at else None)
        if at == len(tails):
            tails.append(j)
            ends.append(k)
        else:
            tails[at], ends[at] = j, k
    chain, k = [], ends[-1] if ends else None
    while k is not None:
        chain.append(pairs[k])
        k = back[k]
    return chain[::-1]


def _diff_lines(a, b, *, details=None):
    """Строки a, которых нет на своём месте в b (gone), и строки b, которых нет в a (came).

    Сравнение по порядку: перестановка и перенос строк — потеря. Значение — номер строки напротив
    при замене одной строки другой или None. Общий бюджет — первичный поиск опор по входу плюс
    CONFLICT_DIFF_WORK для уточнения. Что в него не уложилось, считается целиком потерей и
    появлением (оценка сверху); details сообщает, что результат огрублён."""
    gone, came = {}, {}
    budget = core.CONFLICT_DIFF_WORK + 5 * (len(a) + len(b))
    if details is not None:
        details["approximate"] = False
    work = [(0, len(a), 0, len(b))]
    while work:
        a1, a2, b1, b2 = work.pop()
        while a1 < a2 and b1 < b2 and a[a1] == b[b1]:
            a1, b1 = a1 + 1, b1 + 1
        while a1 < a2 and b1 < b2 and a[a2 - 1] == b[b2 - 1]:
            a2, b2 = a2 - 1, b2 - 1
        cells = (a2 - a1) * (b2 - b1)
        if a1 < a2 and b1 < b2 and cells <= CONFLICT_DIFF_CELLS and cells <= budget:
            budget -= cells
            matcher = difflib.SequenceMatcher(None, a[a1:a2], b[b1:b2], autojunk=False)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag == "equal":
                    continue
                paired = min(i2 - i1, j2 - j1)
                for k in range(i2 - i1):
                    gone[a1 + i1 + k] = b1 + j1 + k if k < paired else None
                for k in range(j2 - j1):
                    came[b1 + j1 + k] = a1 + i1 + k if k < paired else None
            continue
        anchors = []
        if a1 < a2 and b1 < b2:
            cost = 5 * ((a2 - a1) + (b2 - b1))     # поиск опор тоже работа, и вложенные опоры не бесплатны
            if cost <= budget:
                anchors = core._anchors(a[a1:a2], b[b1:b2])
            budget -= cost
        if not anchors:
            if details is not None and a1 < a2 and b1 < b2:
                details["approximate"] = True
            gone.update((i, None) for i in range(a1, a2))
            came.update((j, None) for j in range(b1, b2))
            continue
        last_i, last_j = 0, 0
        for i, j in anchors:
            work.append((a1 + last_i, a1 + i, b1 + last_j, b1 + j))
            last_i, last_j = i + 1, j + 1
        work.append((a1 + last_i, a2, b1 + last_j, b2))
    return gone, came


_ZERO_WIDTH = {ord(c): None for c in "​‌‍⁠"}
_WIDE_SPACES = {ord(c): " " for c in "       "}


def _invisible_note(one, other):
    """Если строки различаются только невидимыми знаками, сказать об этом словами; иначе пустая строка."""
    kinds = []
    for label, fix in (("метка порядка байтов (BOM)", lambda t: t.replace("﻿", "")),
                       ("знаки нулевой ширины", lambda t: t.translate(_ZERO_WIDTH)),
                       ("неразрывные пробелы вместо обычных", lambda t: t.translate(_WIDE_SPACES)),
                       ("пробелы или табуляция в конце строки", lambda t: t.rstrip(" \t"))):
        fixed = fix(one), fix(other)
        if fixed != (one, other):
            kinds.append(label)
        one, other = fixed
    return "Различие только в невидимых знаках: " + ", ".join(kinds) + "." if kinds and one == other else ""


def _view(line, partner):
    """Строка для показа и признак, что она сокращена. Длинную строку показываем вокруг места различия."""
    line = _show_text(line)
    if len(line) <= CONFLICT_SHOWN_CHARS:
        return line, False
    if partner is None:
        return line[:CONFLICT_SHOWN_CHARS] + "…", True
    same = len(os.path.commonprefix([line, _show_text(partner)]))
    start = max(0, min(same - 80, len(line) - CONFLICT_SHOWN_CHARS))
    end = start + CONFLICT_SHOWN_CHARS
    return ("…" if start else "") + line[start:end] + ("…" if end < len(line) else ""), True


def _present(lines, marks, other):
    """Первые строки различий для показа, пометки к ним и признак, что показано всё."""
    order = sorted(marks)
    shown, notes, whole = [], [], len(order) <= CONFLICT_SHOWN_LINES
    for index in order[:CONFLICT_SHOWN_LINES]:
        partner = None if marks[index] is None else other[marks[index]]
        text, cut = _view(lines[index], partner)
        shown.append(text)
        notes.append("" if partner is None else _invisible_note(lines[index], partner))
        whole = whole and not cut
    return shown, notes, whole


def _eol_names(text):
    plain = text.replace("\r\n", "")
    return [name for name, found in (("CRLF", "\r\n" in text), ("CR", "\r" in plain),
                                     ("LF", "\n" in plain)) if found]


def _file_notes(mine, theirs, encoding):
    """Слова о том, что в самих файлах отличается и не видно в строках: кодировка, BOM, концы строк."""
    notes = []
    if encoding == "utf-16":
        notes.append("Копия записана в кодировке UTF-16: программа показала её расшифрованной. "
                     "Скачивается копия без изменений, байт в байт.")
    elif encoding == "unknown":
        notes.append("Копия записана не в UTF-8 (или это UTF-16 без метки: в тексте есть нулевые знаки), "
                     "и по ней нельзя точно определить кодировку, поэтому показ неточный: непонятные знаки заменены на «�». Скачивается копия без изменений, байт в байт.")
    if theirs is not None:
        if mine.startswith("﻿") != theirs.startswith("﻿"):
            notes.append("В начале файла есть невидимая метка BOM: " + (
                "она есть в вашей копии и её нет в версии программы." if mine.startswith("﻿")
                else "она есть в версии программы и её нет в вашей копии."))
        ends, theirs_ends = _eol_names(mine), _eol_names(theirs)
        if ends != theirs_ends and mine and theirs:
            notes.append("Концы строк различаются: в вашей копии " + (", ".join(ends) or "нет") +
                         ", в версии программы " + (", ".join(theirs_ends) or "нет") + ".")
        if mine and theirs and mine.endswith(("\n", "\r")) != theirs.endswith(("\n", "\r")):
            notes.append("Различается конец файла: в одной из версий последняя строка не закрыта переводом строки.")
    return notes


def preview_conflict(recording_id, conflict_id, kind="document"):
    """Показать копию человека и сравнение с последней версией программы; ничего не записывает.

    kind — область конфликта: document или conspect."""
    import recordings
    store = recordings.open_store()
    try:
        store.current_identity()
        row = _conflict_row(store, recording_id, conflict_id, kind)
        facts = _conflict_facts(store, row)
        reason, can_replace, snapshot, copy_problem = facts["reason"], facts["can_replace"], facts["snapshot"], None
        try:
            observed = _observed_bytes(store, row)
        except core.CoreError as ex:    # копия в базе повреждена: показываем причину, заменять нельзя
            observed, copy_problem = None, str(ex)
            reason, can_replace, snapshot = copy_problem, False, None
        program, encoding, newlines_only, notes = facts["program"], None, False, []
        gone = came = {}
        mine = theirs = []
        text = None
        comparison = {"approximate": False}
        if observed is not None:
            text, encoding, _ = _decode_copy(observed)
            program_text = None if program is None else program.decode("utf-8", errors="surrogateescape")
            if program_text is not None:
                mine, theirs = _lines(text), _lines(program_text)
                gone, came = _diff_lines(mine, theirs, details=comparison)
                newlines_only = text != program_text and mine == theirs
            notes = _file_notes(text, program_text, encoding)
            if comparison["approximate"]:
                notes.append("Сравнение огрублено: число строк — оценка сверху, а не точное число изменений. "
                             "В списки могли попасть совпадающие строки. Сохранённая копия доступна целиком.")
        waits = _unresolvable_wait(store, row, _conflict_rows(store, row["scope"])) if can_replace else None
        if waits:
            notes.append(waits)
        removed, removed_notes, whole_removed = _present(mine, gone, theirs)
        added, added_notes, whole_added = _present(theirs, came, mine)
        shown_text = None if text is None else _show_text(text)
        return {"conflict_id": conflict_id, "kind": row["kind"], "relative_path": row["relative_path"],
                "observed_hash": row["observed_hash"], "observed_size": row["observed_size"],
                "preserved": row["preserved"],
                "preview": None if shown_text is None else shown_text[:CONFLICT_PREVIEW_CHARS],
                "truncated": shown_text is not None and len(shown_text) > CONFLICT_PREVIEW_CHARS,
                "file": str(_shown_file(row, {})), "file_state": facts["file_state"],
                "removed": removed, "added": added, "removed_total": len(gone), "added_total": len(came),
                "removed_notes": removed_notes, "added_notes": added_notes,
                "shown_all": whole_removed and whole_added, "newlines_only": newlines_only,
                "encoding": encoding, "file_notes": notes, "copy_problem": copy_problem,
                "comparison_approximate": comparison["approximate"],
                "also_replaces": facts["also_replaces"] if can_replace else [],
                "waits_for": facts["waits_for"] if can_replace else [], "waits_blocked": bool(waits),
                "stops_for": facts["stops_for"] if can_replace else [],
                "stops_changed": facts["stops_changed"] if can_replace else [],
                "effect": facts["effect"] if can_replace else None,
                "can_replace": can_replace, "reason": reason, "snapshot": snapshot}
    finally:
        store.close()


def conflict_copy(recording_id, conflict_id, kind):
    """Сохранённые байты копии человека целиком и имя для скачивания; ничего не меняет и не читает файл."""
    import recordings
    store = recordings.open_store()
    try:
        store.current_identity()
        row = _conflict_row(store, recording_id, conflict_id, kind)
        data = _observed_bytes(store, row)
        if data is None:
            raise core.CoreError("Копия не сохранена: файл был больше 8 МиБ. Заберите его прямо из папки записи.")
        return {"data": data, "name": _copy_name(row)}
    finally:
        store.close()


def _is_journal_stop(ex):
    """Запись свёртки остановлена журналом: файлы свёртки менялись после сбоя, и программа не продолжает сама."""
    return isinstance(ex, ValueError) and "ручное восстановление" in str(ex)


def _journal_blockers(store, row):
    """Файлы, из-за которых журнал свёртки не даёт продолжить запись: (имя, хэши журнала, имя журнала).

    Журнал один на запись, поэтому мешать может и файл другой свёртки из той же папки."""
    import conspect
    import documents
    import recordings
    found = []
    try:
        binding = recordings.document_binding(store, row["recording_id"])
        root = documents._authorized_root(store, binding["root_id"], binding["root"])
        json_relative = Path(binding["paths"]["json"])
        journal, exists = documents._read_only_target(root, str(json_relative) + ".conspect.pending")
        if not exists:
            return found
        record = json.loads(journal.read_text(encoding="utf-8"))
        if record.get("version") != 1 or not isinstance(record.get("files"), list):
            return found
        for item in record["files"]:
            name = item["name"]
            if (not isinstance(name, str) or Path(name).name != name
                    or not name.endswith((".conspect.json", ".conspect.md"))):
                return []
            relative = (json_relative.parent / name).as_posix()
            path, exists = documents._read_only_target(root, relative)
            digest = conspect._digest(path.read_bytes()) if exists else None
            hashes = (item["old_hash"], item["new_hash"])
            if digest not in hashes:
                found.append((relative, hashes, journal.name, binding["root_id"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return found


def _journal_reason(store, row):
    """Почему журнал остановил запись: какой файл мешает и есть ли выход на этом экране."""
    head = ("Запись файлов свёртки остановлена журналом: после прошлого сбоя файлы свёртки изменились, и программа "
            "не продолжает сама, чтобы не затереть вашу правку. Сначала сохраните свою новую правку отдельно "
            "(скопируйте файл в другое место). ")
    blockers = _journal_blockers(store, row)
    if not blockers:
        return head + ("Какой файл мешает, определить не удалось, и выхода на этом экране нет: нужно "
                       "ручное восстановление рядом с файлами записи.")
    rows = _conflict_rows(store, row["scope"])
    parts = []
    for relative, hashes, journal, root_id in blockers:
        name = Path(relative).name
        copies = []
        for other in reversed(rows):
            if (other["recording_id"] == row["recording_id"] and other["root_id"] == root_id
                    and os.path.normcase(str(Path(other["relative_path"]))) == os.path.normcase(str(Path(relative)))
                    and other["preserved"] and other["observed_hash"] in hashes):
                try:
                    if _observed_bytes(store, other) is not None:
                        copies.append(other)
                except core.CoreError:
                    pass
        if copies:
            parts.append(f"Мешает файл «{name}» (журнал «{journal}»): верните на его место его сохранённую копию "
                         f"(скачайте её как «{_copy_name(copies[0])}» и переименуйте в «{name}») и нажмите «Повторить».")
        else:
            parts.append(f"Мешает файл «{name}» (журнал «{journal}»): он изменён после сбоя, а подходящей его копии "
                         "у программы нет, поэтому выхода на этом экране нет: нужно ручное восстановление "
                         "этого файла и журнала вне экрана.")
    return head + " ".join(parts)


def _failure_reason(store, row, ex):
    """Настоящая причина, по которой файл не записан, когда она известна по ошибке записи."""
    import documents
    import storage
    if _is_journal_stop(ex):
        return _journal_reason(store, row)
    if isinstance(ex, documents.DamagedCopy):
        return str(ex) + " После изменения файла нажмите «Повторить»."
    if isinstance(ex, storage.Busy) or (isinstance(ex, sqlite3.OperationalError)
                                        and ("locked" in str(ex).lower() or "busy" in str(ex).lower())):
        return ("База записей была занята другой операцией. Решение принято; подождите немного "
                "и нажмите «Повторить».")
    if isinstance(ex, OSError):
        return ("Файл не удалось записать: возможно, он открыт в другой программе или недоступен "
                f"(причина: {ex}). Закройте программы, где он открыт, и нажмите «Повторить».")
    return ("При записи файла программа остановилась с ошибкой "
            f"(причина: {type(ex).__name__}: {ex}). Нажмите «Повторить»; если ошибка повторится, сообщите о ней.")


def _file_words(row, digest):
    """Что сказать о файле по его сверенному содержимому, а не по догадке о том, дошла ли запись."""
    if digest == row["observed_hash"]:
        return " Файл по-прежнему такой, как ваша правка: версия программы в него не записана."
    return (" Файл сейчас не совпадает ни с вашей сохранённой правкой, ни с последней версией программы. "
            "Причину изменения по этой проверке установить нельзя. Сверьте его содержимое.")


def _unresolvable_wait(store, row, rows):
    """Открытый конфликт того же объекта, который на экране не решить, но запись этого файла его ждёт."""
    stuck = sorted({Path(other["relative_path"]).name for other in rows
                    if other["object"] == row["object"] and other["conflict_id"] != row["conflict_id"]
                    and not other["resolved"] and (not other["preserved"] or other["kind"].startswith("archive_")
                                                   or _copy_problem(store, other))})
    if not stuck:
        return None
    names = ", ".join(f"«{name}»" for name in stuck)
    return (f"Запись этого файла ждёт решения по другому файлу той же записи: {names}. Но решить его на этом экране "
            "нельзя (файл больше 8 МиБ, это архив или его копия повреждена), нужен отдельный ручной разбор. До него "
            "этот файл останется как есть, даже если решение о замене принято.")


def _next_step(store, row, rows, problem):
    """Карточка принятого, но не записанного решения: (что будет с файлом, слова человеку)."""
    import documents
    program = core._program_version(store, row)[1]
    found, digest = _file_at(store, row, row["relative_path"])
    state = found if found != "ok" else "same" if digest == row["observed_hash"] else "changed"
    waits = _waits_for(row, rows)
    stops, changed = _set_stops(store, row, rows, program, state)
    effect = _effect(row, state, waits, stops)
    waiting = ""
    if waits:
        waiting = _unresolvable_wait(store, row, rows) or (
            "Запись этого файла ждёт решения по другому файлу той же записи (он среди ждущих решения).")
    if problem:
        if state == "missing":
            text = ("Файла на прежнем месте нет, а его сохранённая копия повреждена, скачать её нельзя: "
                    "нужен ручной разбор вне экрана.")
        elif state == "same":
            text = ("Сохранённая копия повреждена, поэтому файл заменён не будет"
                    + (", даже когда ожидание другого файла кончится. " if waits else ". ") + documents.DAMAGED_EXIT)
        elif state == "changed":
            text = ("Сохранённая копия повреждена, но файл уже изменён. Заменён он не будет: когда запись дойдёт "
                    "до него, программа покажет новый конфликт, а если файл не больше 8 МиБ, сохранит его новую копию.")
        else:
            text = "Сохранённая копия повреждена, а файл сейчас не читается: освободите его и обновите список."
        return effect, f"{waiting} {text}".strip()
    if waits:
        return effect, (waiting + " Если тот файл будет решён, программа допишет этот, если вы его с тех пор "
                        "не меняли; если меняли, появится новый конфликт.")
    if state == "missing":
        return effect, _missing_text(row, "и нажмите «Повторить».")
    if state == "unavailable":
        return effect, "Файл сейчас нельзя прочитать, записать его программа не может. Освободите его и повторите."
    if effect == "recopy":
        return effect, ("Файл изменён после принятого решения, поэтому заменён не будет: при повторе программа "
                        "покажет новый конфликт, а если файл не больше 8 МиБ, сохранит его новую копию.")
    if effect == "stopped" and changed:
        return effect, ("Этот файл сейчас не будет записан: запись встанет раньше — " + _stops_words(stops, changed)
                        + ". Выход указан в карточке того файла.")
    if effect == "stopped":
        return effect, ("Этот файл не будет записан, пока не разобрана повреждённая копия: "
                        + ", ".join(f"«{name}»" for name in stops) + ". Выход указан в карточке того файла.")
    return effect, ("Принятое решение программа может довести и сама, при любой следующей записи файлов этой записи, "
                    "не спрашивая снова, если файл не меняли и другие файлы записи не помешают.")


def _file_outcome(store, row, failure):
    """Итог записи по самому файлу: что в нём лежит сейчас."""
    import documents
    state, digest = _file_at(store, row, row["relative_path"])
    if digest == documents._digest(core._program_version(store, row)[1][row["kind"]]):
        return {"outcome": "replaced", "new_conflict_id": None, "reason": None}
    rows = [other for other in _conflict_rows(store, row["scope"]) if other["object"] == row["object"]]
    fresh = [other for other in rows if not other["resolved"] and other["seq"] > row["seq"]
             and other["relative_path"] == row["relative_path"]]
    if fresh:
        return {"outcome": "changed", "new_conflict_id": fresh[-1]["conflict_id"], "reason": None}
    waiting = any(not other["resolved"] for other in rows)
    problem = _copy_problem(store, row) if waiting or state == "missing" else None
    if problem:
        reason = _next_step(store, row, rows, problem)[1]
    elif waiting:
        reason = _unresolvable_wait(store, row, rows) or (
            "Запись этого файла ждёт решения по другому файлу той же записи (он среди ждущих решения). "
            "Если тот файл будет решён, программа допишет этот, если вы его с тех пор не меняли; "
            "если меняли, появится новый конфликт.")
    elif state == "missing":
        reason = _missing_text(row, "и нажмите «Повторить».")
    elif state == "unavailable":
        reason = ("Файл сейчас нельзя прочитать: он занят другой программой, недоступен или на его месте папка "
                  "либо ссылка. Освободите его и нажмите «Повторить».")
    elif failure is not None:
        reason = _failure_reason(store, row, failure) + _file_words(row, digest)
    else:
        reason = ("Программа не дописала этот файл: очередь записи остановилась, возможно, на другой записи "
                  "из той же папки. Нажмите «Повторить»; если не помогает, закройте программы, где открыты "
                  "файлы этой записи." + _file_words(row, digest))
    return {"outcome": "not_written", "new_conflict_id": None, "reason": reason}


def _write_and_report(store, row):
    """Довести запись файлов объекта и сообщить итог по самому файлу, а не по очереди."""
    import recordings
    failure = None
    try:
        if row["scope"] == "document":
            recordings.materialize_recording(store, row["recording_id"])
        else:
            recordings.materialize_conspects(store, row["recording_id"], conspect_id=row["conspect_id"])
    except Exception as ex:    # решение уже записано, и ответ всегда по факту: что лежит в файле
        failure = ex
    try:
        return _file_outcome(store, row, failure)
    except Exception as ex:    # итог проверить нельзя, но решение записано: об этом и отвечаем, а не обрываем ответ
        return {"outcome": "not_written", "new_conflict_id": None,
                "reason": "Решение принято, но проверить, что лежит в файле, не удалось: "
                          + (str(ex) if isinstance(ex, core.CoreError) else explain_error(ex))
                          + " Откройте список позже: если файл не заменён, появится кнопка «Повторить»."}


def _replace_file(store, row, snapshot=None):
    """Записать решение «заменить файл версией программы» и довести запись. Файл проверяется до решения."""
    import recordings
    import storage
    facts = _conflict_facts(store, row)
    if not facts["can_replace"]:
        raise core.CoreError(facts["reason"])
    if snapshot is not None and facts["snapshot"] != snapshot:
        raise core.CoreError("Показанное сравнение устарело: конфликт или версия программы изменились. "
                        "Откройте сравнение заново.")
    try:     # без копии (файл больше 8 МиБ) закрывается лишь конфликт, файл уже равен версии программы и не меняется
        result = getattr(store, f"resolve_{row['scope']}_conflict")(
            row["conflict_id"], str(uuid.uuid4()), recordings.operation_context(store, "human"),
            **({} if row["preserved"] else {"without_copy": True}))
    except (storage.Busy, sqlite3.Error) as ex:
        raise core.CoreError("Решение не записано, файл не тронут. " + explain_error(ex)) from ex
    except (OSError, ValueError, storage.StorageError) as ex:
        raise core.CoreError("Решение не записано, файл не тронут. " + explain_error(ex)) from ex
    return {**result, **_write_and_report(store, row)}


def replace_conflict_file(snapshot):
    """Экран: заменить файл, только если человек видел сравнение (snapshot из preview_conflict) и оно не устарело."""
    import recordings
    if not isinstance(snapshot, dict):
        raise core.CoreError("Нет сравнения, которое видел человек: откройте его и проверьте, что пропадёт.")
    store = recordings.open_store()
    try:
        store.current_identity()
        row = _conflict_row(store, snapshot.get("recording_id"), snapshot.get("conflict_id"),
                            snapshot.get("scope"))
        return _replace_file(store, row, snapshot)
    finally:
        store.close()


def retry_conflict_file(recording_id, conflict_id, kind):
    """Повторить только запись файлов по уже принятому решению: без новых решений и ревизий."""
    import recordings
    store = recordings.open_store()
    try:
        store.current_identity()
        row = _conflict_row(store, recording_id, conflict_id, kind)
        item = _conflict_item(store, row, _conflict_rows(store, kind), {})
        if item["status"] == "damaged":
            raise core.CoreError(item["problem"])
        if item["status"] == "open":
            raise core.CoreError("Конфликт ещё не решён: повторять нечего. Сначала выберите, что делать с файлом.")
        if item["status"] == "resolved":
            raise core.CoreError("Повторять нечего: файл уже записан, или вы вернули на место свою копию, "
                            "или по этому файлу есть более новый конфликт.")
        return _write_and_report(store, row)
    finally:
        store.close()


def _damaged_copies_warning(copies):
    """Предупреждение о повреждённых копиях. Первая строка без путей: её получает и агент."""
    if not copies:
        return []
    return [f"Повреждённых сохранённых копий правок: {len(copies)}. В резерве они такие же повреждённые: "
            "вернуть по ним правку нельзя. Если файл с правкой ещё цел, сохраните его отдельно.",
            *(f"- «{item['relative_path']}» — конфликт {item['conflict_id']}" for item in copies)]


def _not_written_warning(rows):
    """Предупреждение о ревизиях, которые восстановление могло записать, но не записало: ждут в очереди или встали
    на файле, изменённом вне программы.

    Конфликты, пришедшие из резерва, сюда не входят: они видны на экране конфликтов, как и раньше.
    Первая строка без путей и имён: её получает и агент."""
    if not rows:
        return []
    count = len({row["recording_id"] for row in rows})
    return [f"Восстановлено, но не все файлы записей сформированы: записей — {count}, ревизий — {len(rows)}. "
            "Если файл занят другой программой или защищён от записи, закройте его или снимите защиту; затем "
            "запустите sync_recording_documents для записи или повторите действие с ней — файлы допишутся.",
            *(f"- запись {row['recording_id']}, ревизия {row['document_revision']}: " + _not_written_reason(row)
              for row in rows)]


def _conspect_restore_warning(materialized, not_written, conflicts):
    """Итог формирования файлов свёрток; конфликты и незаписанные файлы не должны выглядеть успехом."""
    if not not_written and not conflicts:
        return []
    lines = [f"Свёртки восстановлены не полностью: записано — {len(materialized)}, "
             f"не создано — {len(not_written)}, конфликтов — {len(conflicts)}."]
    lines.extend(
        f"- запись {row['recording_id']}, свёртка «{row['name']}», ревизия {row['revision']}: {row['reason']}"
        for row in not_written)
    lines.extend(
        f"- запись {row['recording_id']}, свёртка «{row['name']}», ревизия {row['revision']}: "
        "файл изменён вне программы — решите конфликт на экране (rt.py screen)"
        + (": " + ", ".join(item["relative_path"] for item in row["files"]) if row["files"] else "")
        for row in conflicts)
    return lines


def _not_written_reason(row):
    if row.get("state") == "conflict":
        return "файл записи изменён вне программы — решите на экране конфликтов (rt.py screen)"
    if row["error_code"] == "busy":
        return "файл занят другой программой или защищён от записи"
    return "ждёт предыдущую ревизию этой записи"


def backup_destination_warning(destination):
    """БД-8а: предупреждение, если файл резерва ляжет в облачную папку или на сетевой диск ([] — нет). Только читает
    признаки папки, ничего не меняет; сбой проверки — без предупреждения."""
    try:
        import cloudpaths
        found = cloudpaths.warning(destination, "backup")
    except Exception:
        return []
    return [found] if found else []


def backup_destination_check(destination):
    """Для экрана и rt.py до создания копии: {"warning": [...], "blocked": bool}. blocked — сетевой диск: там резерв
    не создаётся вовсе (storage.check_local_path), поэтому «создать всё равно» не предлагается (T272-4)."""
    warning = backup_destination_warning(destination)
    blocked = False
    if warning:
        try:
            import cloudpaths
            blocked = cloudpaths.classify(destination)["kind"] == cloudpaths.NETWORK
        except Exception:
            blocked = False
    return {"warning": warning, "blocked": blocked}


def backup_store(destination, on_stage=None):
    """Понятная операция резерва состояния: новый неактивный файл БД и отчёт проверки копии.

    Назначение может быть на съёмном диске (БД-7). on_stage(этап) — ход для фонового резерва экрана."""
    import recordings
    store = recordings.open_store()
    try:
        store.current_identity()
        report = store.backup(destination, allow_damaged_copies=True, on_stage=on_stage)
        # облако — первой строкой: строки о повреждённых копиях после первой содержат пути, агент их не получает
        warning = backup_destination_warning(destination) + _damaged_copies_warning(report.get("damaged_copies"))
        if report.get("staging_left"):         # T264-4: резерв создан, временный файл не удалился
            warning.append(f"Резерв создан, но временный файл ({len(report['staging_left'])}) рядом с ним или с базой "
                           "не удалился: его держит другая программа. Это не резерв; удалите его позже вручную "
                           "(имя оканчивается на .incomplete-…), когда программа его отпустит.")
        return {"destination": str(destination), "report": report, **({"warning": warning} if warning else {})}
    finally:
        store.close()


def leftovers_report():
    """Остатки после обрывов (БД-9а): незавершённые копии базы рядом с ней и в db-backups, временные файлы
    документов в зарегистрированных корнях — только список, ничего не удаляется и не открывается (leftovers.py).
    Корни читаются из базы живым чтением; не прочиталась база — проверяются только папки базы и резервов."""
    import leftovers
    import paths
    import recordings
    import storage
    database = Path(paths.STATE_DB)
    roots, note = [], None
    if not database.exists():         # T275-5: поиск неполный — сказать, а не скрыть блок
        note = "корни документов не проверены: рабочей базы нет"
    elif not database.is_file():
        note = "корни документов не проверены: рабочая база — не обычный файл"
    else:
        try:
            store = recordings.open_store(readonly=True)
            try:
                roots = [row["path"] for row in store.db.execute("SELECT path FROM allowed_roots ORDER BY path")]
            finally:
                store.close()
        except (storage.StorageError, sqlite3.Error, ValueError) as ex:
            note = f"корни документов не проверены: база не прочиталась ({explain_error(ex)})"
    report = leftovers.find(database, roots)
    if note:
        report["note"] = note
    return report


def inspect_backup(backup_path):
    """Прочитать резервную копию только для чтения: корни, пользователи, число записей, повреждённые копии.

    Резерв никто не пишет: он открывается как снимок и следов рядом не оставляет (БД-2). Если вместо резерва
    указана рабочая база программы, её может писать другой процесс — тогда живое чтение (mode=ro) под её обычным
    именем. Второе имя рабочей базы (жёсткая ссылка, например оставшийся после восстановления `.incomplete-*`) —
    отказ, файл не открывается: SQLite искал бы журнал рядом со вторым именем и не видел бы журнал программы
    (T267-1; решение Архитектора по T264-6 — отказ, а не чтение под основным именем)."""
    import storage
    working = _working_database_name(backup_path)
    if working == "second":
        raise core.CoreError(_SECOND_NAME_REFUSAL.format(path=backup_path))
    if working == "same":
        store = storage.open_store_readonly(str(backup_path))
    elif _on_removable_drive(backup_path):
        store = _open_removable_backup(Path(backup_path))
    else:
        store = storage.open_snapshot_readonly(str(backup_path))
    try:
        roots = store.restore_locations()
        users = [dict(row) for row in store.db.execute(
            "SELECT user_id, display_name FROM local_users ORDER BY display_name")]
        recordings_count = store.db.execute("SELECT count(*) FROM recordings").fetchone()[0]
        damaged = storage.damaged_conflict_copies(store.db)
        return {"path": str(backup_path), "roots": roots, "users": users,
                "recordings": recordings_count, "damaged_copies": damaged,
                "warning": _damaged_copies_warning(damaged),
                "restore_guard_locked": bool(store.db.execute(
                    "SELECT locked FROM restore_guard WHERE id=1").fetchone()[0])}
    finally:
        store.close()


def _on_removable_drive(path):
    """Резерв лежит на съёмном диске (флешка, карта памяти; Windows). Резерв туда кладёт сама программа (БД-7)."""
    import storage
    if os.name != "nt":
        return False
    try:
        return storage._drive_type(Path(path).resolve()) == storage._DRIVE_REMOVABLE
    except (OSError, RuntimeError, ValueError):
        return False


def _open_removable_backup(backup):
    """T264-1: резерв на съёмном диске — только чтение, как его читает шаг 1 восстановления (_copy_backup):
    без служебных файлов рядом — неизменяемым (следов на носителе нет), иначе mode=ro. Общий читатель хранилища
    принимает только несъёмный диск: так он защищает живые базы, а резерв никто не пишет."""
    import storage
    uri = backup.resolve().as_uri() + ("?mode=ro" if _side_files(backup) else "?mode=ro&immutable=1")
    try:
        db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    except sqlite3.OperationalError as exc:
        raise storage.StorageError("cannot open database") from exc
    db.row_factory = sqlite3.Row
    try:
        return storage._readonly_store(db)
    except sqlite3.DatabaseError as exc:
        raise storage.UnsupportedSchema("invalid or unsupported database") from exc


_SECOND_NAME_REFUSAL = (
    "«{path}» — не резерв, а второе имя рабочей базы программы (тот же файл под другим именем, жёсткая ссылка). "
    "Открывать его нельзя, пока работает программа: SQLite не увидел бы журнал программы и прочитал бы прежнее "
    "состояние, а рядом со вторым именем появился бы второй журнал того же файла. Файл не открыт, ничего не "
    "изменено. Закройте программу и удалите это имя (сама база при этом останется) или укажите настоящий резерв")


_UNKNOWN_NAME_REFUSAL = (
    "Не удалось проверить, не второе ли «{path}» имя рабочей базы программы ({error}). Файл не открыт, ничего не "
    "изменено: если это второе имя, SQLite прочитал бы прежнее состояние. Повторите позже или закройте программу")


def _working_database_name(path):
    """Тот ли это файл, что рабочая база paths.STATE_DB: "same" — то же имя (та же папка и то же имя без учёта
    регистра в Windows: SQLite найдёт тот же -wal), "second" — тот же файл под другим именем, None — другой файл
    или рабочей базы нет (её имя не найдено — второго имени у неё нет). Любая другая ошибка сравнения, в том числе
    «нет файла» у указанного пути или папки (компонент пути мог быть временно недоступен), — отказ core.CoreError:
    файл не открывать, как второе имя (T275-8, T275b-1)."""
    import paths
    database = Path(paths.STATE_DB)
    try:
        info = os.stat(database)
    except FileNotFoundError:
        return None
    except OSError as ex:
        raise core.CoreError(_UNKNOWN_NAME_REFUSAL.format(path=path, error=type(ex).__name__)) from ex
    if not stat.S_ISREG(info.st_mode):
        return None
    try:
        if not os.path.samefile(path, database):
            return None
        given = Path(path)
        same_folder = os.path.samefile(given.parent if str(given.parent) else ".", database.parent)
    except OSError as ex:
        raise core.CoreError(_UNKNOWN_NAME_REFUSAL.format(path=path, error=type(ex).__name__)) from ex
    return "same" if same_folder and os.path.normcase(given.name) == os.path.normcase(database.name) else "second"


_SIDE_SUFFIXES = ("-wal", "-shm", "-journal")     # служебные файлы SQLite рядом с базой: набор с ней одно целое
_SQLITE_HEADER = b"SQLite format 3\x00"
# Замена базы опирается на Windows: открытый файл не переименовывается, удержание `storage.FileHold`. Вне Windows
# (переход на Linux — будущая цель владельца, срок не определён) замена существующей базы пока — отказ.
_REPLACE_SUPPORTED = os.name == "nt"
_BUSY_HINT = ("закройте программу (сервер в приложении ИИ-агента, экран rt.py screen, идущую обработку) "
              "и повторите")


class _Refused(Exception):
    """Отказ восстановления; restore_from_backup допишет, что после него осталось. shm — отказ случился после того,
    как SQLite открывал прежнюю базу, и её -shm мог измениться."""

    def __init__(self, text, *, shm=False):
        super().__init__(text)
        self.shm = shm


def _side_files(path):
    """Служебные файлы SQLite, которые сейчас лежат рядом с базой path (в том числе битые ссылки)."""
    return [Path(str(path) + suffix) for suffix in _SIDE_SUFFIXES if os.path.lexists(str(path) + suffix)]


def _non_empty(path):
    """Файл есть и не пуст. Пропавший файл или ошибка чтения размера — «не пуст»: так текст отказа не скроет
    внесённый журнал."""
    try:
        return os.path.getsize(path) > 0
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _rename(source, target):
    """Переименование файла набора; в Windows не заменяет существующий файл. Отдельной функцией — для тестов сбоя."""
    os.rename(source, target)


def _check_backup(backup):
    """Р258-6: непустой журнал рядом с резервом — отказ до любых изменений. Резервы программы делаются без служебных
    файлов, а чей это журнал, не узнать: чужой наложился бы на восстановленную базу (как в S-2), без своего пропали
    бы последние изменения резерва."""
    for side in _side_files(backup):
        if side.name.endswith(("-wal", "-journal")) and os.path.getsize(side) > 0:
            raise _Refused(f"рядом с резервом лежит журнал SQLite «{side}». Резервы программы делаются без него, и "
                           "программа не может узнать, от этого ли он резерва: чужой журнал испортил бы "
                           "восстановленную базу. Переложите файл резерва в отдельную папку без журнала (журнал тогда "
                           "не учтётся) или, если журнал точно его, откройте резерв на запись любой программой SQLite "
                           "и закройте её (журнал войдёт в файл), затем повторите")


def _check_destination_free(destination, replace):
    """До любых изменений: можно ли занять место базы. Ничего не пишет и не создаёт."""
    import storage
    present = os.path.lexists(destination)
    orphans = _side_files(destination)
    if not present and orphans:
        # без основного файла чужой -wal наложился бы на опубликованную базу (S-2): не трогаем, отказ
        raise _Refused("рядом с местом восстановления лежат служебные файлы базы без самой базы: "
                       + ", ".join(str(item) for item in orphans) + ". Рядом с новой базой их оставить нельзя; "
                       "укажите другой путь или перенесите эти файлы вручную")
    if not present:
        return
    if not replace:
        raise _Refused(f"файл {destination} уже существует; укажите другой путь")
    if not _REPLACE_SUPPORTED:
        raise _Refused("замена существующей базы при восстановлении пока поддерживается только в Windows "
                       "(Linux — будущая цель); укажите новый путь")
    if not os.access(destination, os.W_OK):
        raise _Refused("файл прежней базы защищён от записи (атрибут «только чтение» или права доступа): снимите "
                       "защиту и повторите")
    if any(storage.file_held_elsewhere(item) for item in (destination, *orphans)):
        raise _Refused("прежнюю базу сейчас использует другая программа: " + _BUSY_HINT)


def _copy_backup(backup, staged):
    """Шаг 1: копия резерва через SQLite backup API из соединения только на чтение. Резерв без служебных файлов
    открывается неизменяемым и следов не оставляет; при пустом -wal или одном -shm рядом — обычным mode=ro (меняется
    только -shm резерва). Путь резерва на тип диска не проверяется (как и прежним копированием файла)."""
    import storage
    uri = backup.resolve().as_uri() + ("?mode=ro" if _side_files(backup) else "?mode=ro&immutable=1")
    with staged.open("xb"):
        pass
    source = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    try:
        target = storage._connect(staged, "rw")
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def _settle_previous(destination):
    """Шаг 2: прежнюю базу не копировать, а открыть на запись и закрыть: SQLite сам вносит подтверждённое из -wal
    в основной файл и убирает служебные файлы. -> None, если база открылась, иначе причина (не база SQLite: такой
    файл не открывается, его набор откладывается как есть). Остались служебные файлы у читаемой базы — её держит
    другая программа: отказ, ничего не переименовано."""
    import storage
    try:
        with open(destination, "rb") as file:
            header = file.read(len(_SQLITE_HEADER))
    except OSError as ex:
        raise _Refused(f"прежнюю базу не удалось прочитать ({ex})") from ex
    if header != _SQLITE_HEADER:
        # пустой или чужой файл SQLite не открываем: при открытии он удалил бы лежащий рядом -wal
        return "прежний файл базы пуст или не является базой SQLite"
    busy = "прежняя база занята другой программой: " + _BUSY_HINT
    try:
        db = storage._connect(destination, "rw")
    except storage.Busy as ex:
        raise _Refused(busy, shm=True) from ex
    except (storage.StorageError, ValueError) as ex:
        return f"прежняя база не открывается ({ex})"
    unreadable = None
    try:
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError as ex:
        if storage._is_busy(ex):
            raise _Refused(busy, shm=True) from ex
        unreadable = f"прежняя база не читается ({ex})"
    finally:
        db.close()
    if unreadable is None and _side_files(destination):
        raise _Refused("прежнюю базу держит другая программа (её служебные файлы не закрылись): " + _BUSY_HINT,
                       shm=True)
    return unreadable


def _hold_previous(destination, unreadable):
    """Удержать прежнюю базу (и служебные файлы нечитаемого набора) от шага 2 до публикации: пока удержание
    действует, никто не откроет базу, а переименовать её можно. Закрывает окно между проверкой занятости и
    переименованием. -> список удержаний."""
    import storage
    holds = []
    try:
        for item in (destination, *_side_files(destination)):
            holds.append(storage.FileHold(item))
        if unreadable is None and _side_files(destination):
            raise storage.Busy("side files appeared")
    except storage.Busy as ex:
        _release(holds)
        raise _Refused("прежнюю базу только что открыла другая программа: " + _BUSY_HINT, shm=True) from ex
    except OSError as ex:
        _release(holds)
        raise _Refused(f"не удалось удержать прежнюю базу на время восстановления ({ex})", shm=True) from ex
    return holds


def _release(holds):
    for hold in holds:
        hold.close()


def _move_aside(destination):
    """Шаг 3: переименовать прежнюю базу целиком в before-restore-*: сначала основной файл (открытый другой программой
    файл в Windows не переименовывается), затем её служебные файлы с тем же именем, чтобы SQLite нашёл их у
    отложенной базы. Набор не разлучается и не удаляется. -> (новое имя, [(было, стало)])."""
    name = destination.name + ".before-restore-" + time.strftime("%Y%m%d-%H%M%S")
    if any(os.path.lexists(destination.with_name(name + suffix)) for suffix in ("", *_SIDE_SUFFIXES)):
        name += "-" + uuid.uuid4().hex[:8]
    saved = destination.with_name(name)
    moved = []
    try:
        _rename(destination, saved)
        moved.append((destination, saved))
        for side in _side_files(destination):
            target = Path(str(saved) + side.name[len(destination.name):])
            _rename(side, target)
            moved.append((side, target))
    except OSError as ex:
        left = _move_back(moved)
        if left:
            raise _Refused(_not_returned(left)) from ex
        raise _Refused(f"не удалось отложить прежнюю базу ({ex}); прежняя база на месте") from ex
    return saved, moved


def _move_back(moved):
    """Шаг 5: вернуть набор на место — служебные файлы раньше основного (пока основного нет, базу никто не
    откроет без её -wal). -> пары, которые вернуть не удалось."""
    if moved and os.path.lexists(moved[0][0]):
        return list(moved)    # на месте базы чужой файл: служебные файлы к нему не возвращать, набор не разлучать
    left = []
    for original, renamed in reversed(moved):
        try:
            _rename(renamed, original)
        except OSError:
            left.append((original, renamed))
    return left


def _not_returned(left):
    """Что переименовать во что, чтобы вернуть прежнюю базу. Р258-10: если её имя заняла чужая база (сторонняя
    программа SQLite в режиме «создать, если нет» создаёт пустой файл, пока прежняя отложена), текст сначала
    называет, куда отложить чужой файл, — иначе вернуть имя нельзя. Код сам ничего не переименовывает и не удаляет."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ours = {original for original, _ in left}
    steps = []
    for original, renamed in left:
        if os.path.lexists(original):
            aside = original.name + ".foreign-" + stamp

            def move(item):
                return f"«{item}» в «{item.with_name(aside + item.name[len(original.name):])}»"
            # Н258-1: чужие -wal/-shm SQLite убирает, когда чужая программа закрывается, — «если они есть»
            sides = [side for side in _side_files(original) if side not in ours]
            moves = move(original) + (", а также, если они есть, " + ", ".join(map(move, sides)) if sides else "")
            if str(original).endswith(_SIDE_SUFFIXES):
                steps.append(f"если на месте «{original}» ещё лежит чужой файл, сначала переименуйте {moves}, "
                             f"затем «{renamed}» — в «{original}»")
            else:
                steps.append(f"на месте «{original}» появился чужой файл — его создала другая программа, пока "
                             f"прежняя база была отложена; сначала переименуйте {moves}, затем «{renamed}» — в "
                             f"«{original}»")
        else:
            steps.append(f"«{renamed}» должен называться «{original}»")
    return ("восстановление не выполнено, и прежнюю базу не удалось вернуть на место. Ничего не удалено: "
            + "; ".join(steps) + ". Закройте программу и другие программы, открывающие эту папку, и переименуйте "
            "эти файлы вручную в указанном порядке")


def _publish(staged, destination):
    """Шаг 4: опубликовать подготовленный файл без замены (жёсткая ссылка, как в Store.backup)."""
    os.link(staged, destination)


def _with_leftovers(text, staged, state):
    """Текст отказа и что после него осталось и где (Р258-2). «Ничего не изменено» — только если это так."""
    left = []
    if os.path.lexists(staged):
        left.append(f"подготовленная копия резерва «{staged}» — она не подключена к программе, её можно удалить")
    if state["roots"]:
        left.append("документы записей могли быть уже записаны в новые папки: " + ", ".join(state["roots"]))
    if state["settled"]:
        left.append("журнал прежней базы (-wal) внесён в её основной файл и служебные файлы убраны — так делает и "
                    "сама программа при открытии; данные те же")
    elif state["tidied"]:
        # БД-2: пустые -wal и -shm без данных оставляют обрыв процесса или чтение прежней версией (mode=ro); их убрало
        # открытие прежней базы на запись
        left.append("у прежней базы убраны пустые служебные файлы -wal и -shm (их оставляет обрыв программы или "
                    "чтение базы) — так делает и сама программа; данные не менялись")
    if state["shm"]:
        left.append("у прежней базы мог измениться служебный файл -shm (метки SQLite, данные не затронуты)")
    return f"{text}. " + ("Осталось: " + "; ".join(left) + "." if left else "Ничего не изменено.")


def restore_from_backup(backup_path, destination, root_mapping, user_id, *, replace=True):
    """Мастер восстановления: копия резерва получает новые корни и установку, документы
    и свёртки формируются в новых корнях из сохранённых bytes. Живая база подменяется только
    при replace=True и только в Windows: её набор файлов (база, -wal, -shm) переименовывается рядом
    в before-restore-*, ничего не удаляется; из резерва ничего не удаляется (БД-1, S-2).

    Порядок: всё, что может дать отказ, — до записи документов в новые корни: проверка резерва и места, копия,
    validate_copy, переназначение в копии, шаг 2 и удержание прежней базы; затем документы, шаги 3–5."""
    import documents
    import recordings
    import storage
    backup = Path(backup_path).expanduser()
    if not backup.is_file():
        raise core.CoreError("файл резерва не найден")
    destination = Path(destination).expanduser()
    if destination.exists() and (destination.resolve() == backup.resolve() or os.path.samefile(destination, backup)):
        raise core.CoreError("нельзя восстанавливать поверх самого резерва")
    if _working_database_name(backup) == "second":
        raise core.CoreError(_SECOND_NAME_REFUSAL.format(path=backup))
    if not isinstance(root_mapping, dict) or not root_mapping:
        raise core.CoreError("нужно переназначить все документные корни")
    mapping = {str(key): str(value) for key, value in root_mapping.items()}
    for root_id, path in mapping.items():
        if not Path(path).is_dir():
            raise core.CoreError(f"путь документного корня не существует: {path}")
    try:
        _check_backup(backup)
        _check_destination_free(destination, replace)
    except _Refused as ex:
        raise core.CoreError(f"{ex}. Ничего не изменено.") from ex
    staged = destination.with_name(destination.name + ".incomplete-" + uuid.uuid4().hex)
    state = {"roots": [], "shm": False, "settled": False, "tidied": False}

    def refused(text):
        return core.CoreError(_with_leftovers(text, staged, state))

    holds = []
    try:
        try:
            _copy_backup(backup, staged)
        except (OSError, sqlite3.Error, storage.StorageError, ValueError) as ex:
            raise refused(f"не удалось скопировать резерв ({ex})") from ex
        store = None
        try:
            try:
                # повреждённый резерв отвергается, пока в новых корнях ещё ничего не записано; копию этого вызова
                # никто, кроме него, не открывал — чтение снимка (БД-2)
                storage.validate_copy(staged, allow_damaged_copies=True, live=False)
                store = storage.open_store(staged)
                installation_id = str(uuid.uuid4())
                restore_operation_cutoff = store.db.execute(
                    "SELECT COALESCE(MAX(rowid), 0) FROM operations").fetchone()[0]
                original_root_paths = {row["root_id"]: row["path"] for row in store.db.execute(
                    "SELECT root_id, path FROM allowed_roots")}
                document_roots = store.rebind_restored_copy(mapping, installation_id, user_id)
                missing_conspect_outbox = store.db.execute(
                    "SELECT 1 FROM conspects c "
                    "LEFT JOIN conspect_outbox o ON o.conspect_id=c.conspect_id "
                    "AND o.revision=c.current_revision WHERE o.conspect_id IS NULL LIMIT 1").fetchone()
                if missing_conspect_outbox is not None:
                    raise storage.StorageError("нет записи очереди текущей ревизии свёртки")
                remapped_roots = {
                    row["root_id"] for row in store.db.execute("SELECT root_id, path FROM allowed_roots")
                    if os.path.normcase(os.path.abspath(row["path"])) !=
                    os.path.normcase(os.path.abspath(original_root_paths[row["root_id"]]))
                }
                if remapped_roots:
                    with store._transaction():
                        for root_id in remapped_roots:
                            store.db.execute(
                                "UPDATE conspect_outbox SET error_code=? WHERE root_id=? AND state!='synced'",
                                (recordings.restore_pending_marker(restore_operation_cutoff), root_id))
            except (storage.StorageError, ValueError) as ex:
                raise refused(f"восстановление не выполнено ({ex})") from ex
            unreadable = None
            replacing = os.path.lexists(destination)
            try:
                _check_destination_free(destination, replace)
                if replacing:
                    sides = _side_files(destination)
                    journal = any(_non_empty(side) for side in sides if side.name.endswith(("-wal", "-journal")))
                    unreadable = _settle_previous(destination)
                    state["settled"] = unreadable is None and journal
                    state["tidied"] = unreadable is None and bool(sides) and not journal
                    holds = _hold_previous(destination, unreadable)
            except _Refused as ex:
                state["shm"] = state["shm"] or ex.shm
                raise refused(str(ex)) from ex
            state["roots"] = list(document_roots.values())        # отсюда документы могут оказаться в новых корнях
            try:
                materialized = []
                carried = {tuple(row) for row in store.db.execute(          # конфликты из резерва — экран конфликтов
                    "SELECT recording_id, document_revision FROM document_outbox WHERE state='conflict'")}
                for root_id, path in document_roots.items():
                    root = Path(path)
                    if not os.path.lexists(root):
                        documents.checked_root(root.parent)
                        root.mkdir(exist_ok=True)
                    materialized.extend(documents.materialize_pending(store, root_id, documents.checked_root(root)))
                conspects_materialized = []
                conspect_errors = {}
                conspect_heads = [dict(row) for row in store.db.execute(
                    "SELECT conspect_id, recording_id, root_id, current_revision "
                    "FROM conspects ORDER BY recording_id, name")]
                for head in conspect_heads:
                    # При переназначении корня сохраняем только текущую версию: решения о файлах старого корня
                    # неприменимы к новому. Маркер позволяет продолжить после конфликта на новом файле.
                    try:
                        conspects_materialized.extend(
                            {"recording_id": head["recording_id"], "conspect_id": conspect_id,
                             "revision": revision}
                            for conspect_id, revision in recordings.materialize_conspects(
                                store, head["recording_id"], conspect_id=head["conspect_id"],
                                only_conspect=True, restore=head["root_id"] in remapped_roots))
                    except (OSError, recordings.JournalStop) as ex:
                        conspect_errors[head["conspect_id"]] = str(
                            recordings.conspect_export_failure(ex, saved=False))
                    except documents.DamagedCopy:
                        conspect_errors[head["conspect_id"]] = (
                            "сохранённая копия внешней правки свёртки повреждена; выгрузка остановлена")
                    except storage.Conflict:
                        conspect_errors[head["conspect_id"]] = (
                            "состояние файла свёртки изменилось после проверки; выгрузка остановлена")
                conspect_unfinished = [dict(row) for row in store.db.execute(
                    "SELECT c.recording_id, o.conspect_id, c.name, o.revision, o.state, o.error_code "
                    "FROM conspect_outbox o JOIN conspects c USING(conspect_id) "
                    "WHERE o.state!='synced' ORDER BY c.recording_id, c.name, o.revision")]
                conspects_not_written = []
                conspect_conflicts = []
                for row in conspect_unfinished:
                    if row["state"] == "conflict":
                        row["files"] = [dict(item) for item in store.db.execute(
                            "SELECT conflict_id, kind, relative_path FROM conspect_conflicts "
                            "WHERE conspect_id=? AND revision=? AND resolution_operation_id IS NULL ORDER BY rowid",
                            (row["conspect_id"], row["revision"]))]
                        conspect_conflicts.append(row)
                    else:
                        row["reason"] = conspect_errors.get(
                            row["conspect_id"], "файлы свёртки остались в очереди записи")
                        conspects_not_written.append(row)
                # PR 5б-2: занятый или защищённый от записи файл не обрывает восстановление — называем, что осталось
                not_written = [dict(row) for row in store.db.execute(
                    "SELECT recording_id, document_revision, state, error_code FROM document_outbox "
                    "WHERE state IN ('pending', 'conflict') ORDER BY recording_id, document_revision")
                    if (row["recording_id"], row["document_revision"]) not in carried]
                # T356-10: аудио не копируется — назвать, у скольких записей его нет по новым путям
                audio = [row[0] for row in store.db.execute(
                    "SELECT location FROM recordings WHERE audio_root_id IS NOT NULL")]
                audio_missing = sum(not os.path.isfile(location) for location in audio)
                # копия ещё открыта на запись (store): живое чтение видит записанное в её -wal (БД-2)
                validation = storage.validate_copy(staged, allow_damaged_copies=True, live=True)
            except (OSError, storage.StorageError, ValueError) as ex:
                raise refused(f"восстановление не выполнено ({ex}); прежняя база на месте") from ex
        finally:
            if store is not None:
                store.close()
        try:
            storage._release_wal_files(staged)
        except storage.StorageError as ex:
            raise refused(f"восстановление не выполнено ({ex}); прежняя база на месте") from ex
        if _side_files(staged):
            # опубликуется только основной файл: подтверждённое в -wal подготовленной копии пропало бы
            raise refused("восстановление не выполнено: у подготовленной копии не закрылись служебные файлы; "
                          "прежняя база на месте")
        previous_saved_as = None
        warning = []
        moved = []
        if replacing:
            try:
                saved, moved = _move_aside(destination)
            except _Refused as ex:
                raise refused(str(ex)) from ex
            previous_saved_as = str(saved)
            if unreadable:
                warning.append(f"{unreadable}; она отложена как есть вместе со служебными файлами: "
                               + ", ".join(str(renamed) for _, renamed in moved))
        try:
            occupied = ([destination] if os.path.lexists(destination) else []) + _side_files(destination)
            if occupied:
                raise FileExistsError("на месте базы появились файлы: " + ", ".join(str(item) for item in occupied))
            _publish(staged, destination)
        except OSError as ex:
            left = _move_back(moved)
            if left:
                raise refused(_not_returned(left)) from ex
            raise refused(f"не удалось опубликовать восстановленную базу ({ex}); прежняя база на месте") from ex
    finally:
        _release(holds)
    try:
        staged.unlink()       # второе имя того же файла: данные остаются под именем базы
    except OSError:
        warning.append(f"временное имя «{staged}» не убралось. Это не копия, а второе имя той же восстановленной "
                       "базы: не открывайте его ничем, пока работает программа, — иначе база испортится. Удалите "
                       "его после закрытия программы")
    if audio_missing:
        warning.insert(0, f"Аудио не найдено по новым путям у {audio_missing} из {len(audio)} записей. Программа "
                        "аудио не копирует: положите файлы в восстановленные места аудио под прежними именами, иначе "
                        "прослушивание и карточки этих записей не найдут звук.")
    warning = _not_written_warning(not_written) + _damaged_copies_warning(validation.get("damaged_copies")) + warning
    warning.extend(_conspect_restore_warning(conspects_materialized, conspects_not_written, conspect_conflicts))
    return {"destination": str(destination), "installation_id": installation_id,
            "previous_saved_as": previous_saved_as, "validation": validation,
            "materialized": materialized, "not_written": not_written, "audio_missing": audio_missing,
            "conspects": {"materialized": conspects_materialized, "not_written": conspects_not_written,
                          "conflicts": conspect_conflicts},
            **({"warning": warning} if warning else {})}


def find_recording_results(source_path):
    """Найти SQLite-записи исходника независимо от файлов истории задач."""
    import recordings
    store = recordings.open_store()
    try:
        store.current_identity()
        return recordings.find_recordings(store, source_path)
    finally:
        store.close()


def read_recording_result(recording_id):
    """Прочитать текущую SQLite-запись по устойчивому ID без job."""
    import recordings
    store = recordings.open_store()
    try:
        store.current_identity()
        result = recordings.load_recording(store, recording_id)
        result["recording_ref"] = "recording:" + recording_id
        return result
    finally:
        store.close()


def _recording_reference(reference):
    import storage
    try:
        result = read_recording_result(reference[len("recording:"):])
        return {"state": "done", "json": result["json"], "markdown": result["markdown"],
                "recording_id": result["recording_id"], "document_sync": result["document_sync"]}
    except (OSError, ValueError, KeyError, storage.StorageError) as ex:
        raise core.CoreError(f"SQLite-запись недоступна: {ex}") from ex


def sync_recording_documents(recording_id):
    """Повторить безопасную материализацию после commit или перезапуска."""
    import recordings
    store = recordings.open_store()
    try:
        store.current_identity()
        recordings.materialize_recording(store, recording_id)
        binding = recordings.document_binding(store, recording_id)
        path = binding["root"] / binding["paths"]["json"]
        conspects = recordings.refresh_conspects(store, recording_id, path)
        return {"recording_id": recording_id, "document_revision": binding["document_revision"],
                "document_sync": recordings.document_sync_state(store, recording_id, binding["document_revision"]),
                "conspects": conspects}
    finally:
        store.close()


def _unconfirmed_targets(state, answer_ids):
    """Адреса подтверждения (план Р, OR-7): answer_id ответа без автора или «rN» (номер места — программа сама находит
    его единственный неподтверждённый ответ). Один вызов — не больше одного ответа на место.
    -> [(rN, строка ответа)]"""
    import review_pack
    numbers = review_pack.card_order(state.get("manifest"))
    rows = {r["answer_id"]: r for r in state.get("_answer_rows") or []}
    out, places = [], set()
    for ident in answer_ids:
        place = (state.get("places") or {}).get(ident)
        if place is not None:
            waiting = place.get("unconfirmed") or []
            if len(waiting) > 1:
                raise core.CoreError(f"на №{numbers.get(ident, '?')} два ответа без автора — подтвердите один")
            if not waiting:
                raise core.CoreError(f"на №{numbers.get(ident, '?')} нет ответа, ждущего подтверждения")
            ident = waiting[0]
        row = rows.get(ident)
        aid = row["place_key"] if row else None
        if row is None or ident not in ((state.get("places") or {}).get(aid) or {}).get("unconfirmed", []):
            if row is not None and ((state.get("places") or {}).get(aid) or {}).get("state") == review_pack.PLACE_DIVERGED:
                raise core.CoreError("ответы на это место расходятся — выберите ответ в локальной карточке")
            raise core.CoreError("ответ отсутствует, уже подтверждён или имеет человеческое происхождение")
        if aid in places:
            raise core.CoreError(f"на №{numbers.get(aid, '?')} два ответа без автора — подтвердите один")
        places.add(aid)
        out.append((aid, row))
    return out


def prepare_answer_confirmation(recording_id, answer_ids):
    """Снимок и точное содержимое ответов для явного подтверждения человеком. answer_ids — answer_id ответов без
    автора или номера мест «rN» (по одному ответу на место)."""
    import recordings
    import review_pack
    import unicodedata
    if (not isinstance(answer_ids, list) or not 1 <= len(answer_ids) <= 8 or
            any(not isinstance(ident, str) or not ident or len(ident) > 80 for ident in answer_ids) or
            len(set(answer_ids)) != len(answer_ids)):
        raise core.CoreError("выберите от 1 до 8 разных ответов")
    store = recordings.open_store()
    try:
        store.current_identity()
        binding = recordings.document_binding(store, recording_id)
        path = binding["root"] / binding["paths"]["json"]
        import review_answers
        state = review_answers.read_pack_state(path)
        manifest = state.get("manifest") or {}
        items = {item["id"]: item for item in manifest.get("items") or []}
        lines, numbers = [], review_pack.card_order(manifest)
        targets = _unconfirmed_targets(state, answer_ids)
        for ident, row in targets:
            answer = review_pack.row_answer(row)
            item = items.get(ident)
            kind = answer.get("kind")
            question = item.get("question") or "Как правильно?"
            source_text = item.get("text") or ""
            if kind in ("option", "recommended"):
                option = answer.get("option")
                options = item.get("options") or []
                if type(option) is not int or not 0 <= option < len(options):
                    raise core.CoreError("вариант ответа недействителен")
                text = options[option].get("label", "")
                decision = json.dumps(options[option].get("decision") or {}, ensure_ascii=False, sort_keys=True)
            elif kind == "free":
                raise core.CoreError("свободный ответ неизвестного происхождения нужно ввести заново в карточке")
            elif kind in ("revert", "human"):
                text = "отменить ответ" if kind == "revert" else "оставить человеку"
                decision = kind
            else:
                raise core.CoreError("этот тип ответа нельзя подтвердить")
            values = (ident, question, source_text, text, decision)
            if (any(not isinstance(value, str) for value in values) or not text or
                    any(unicodedata.category(ch).startswith("C") for value in values for ch in value)):
                raise core.CoreError("ответ нельзя полностью и однозначно показать для подтверждения")
            detail = [f"Карточка №{numbers[ident]}: {question}; место: {source_text}",
                      f"Ответ: {text}; действие: {decision}"]
            if any(len(line) > 200 for line in detail):
                raise core.CoreError("ответ слишком длинный для полного подтверждения; используйте карточку")
            lines.extend(detail)
        if sum(len(line) + 1 for line in lines) > 900:
            raise core.CoreError("ответы не помещаются в окно подтверждения; выберите меньше")
        ids = [row["answer_id"] for _aid, row in targets]
        encoded = _answer_confirmation_hash(state, ids)
        return {"recording_id": recording_id, "answer_ids": ids,
                "state_hash": hashlib.sha256(encoded).hexdigest(), "lines": lines}
    except (OSError, ValueError, KeyError) as ex:
        raise core.CoreError(f"не удалось подготовить подтверждение ответов: {ex}") from ex
    finally:
        store.close()


def _answer_confirmation_hash(state, answer_ids):
    """Хэш того, что видел человек: исходные строки ответов (не их подтверждения) и карточки их мест."""
    rows = {r["answer_id"]: r for r in state.get("_answer_rows") or []}
    chosen = [rows.get(ident) for ident in answer_ids]
    places = {row["place_key"] for row in chosen if row}
    items = [item for item in (state.get("manifest") or {}).get("items") or [] if item.get("id") in places]
    value = {"version": state.get("version"), "items": items,
             "answers": [None if row is None else {k: row.get(k) for k in (
                 "answer_id", "place_key", "place_uid", "pack_version", "card_rev", "payload", "source",
                 "author_kind", "author_user_id", "state")} for row in chosen]}
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def confirm_review_answers(snapshot):
    """Зафиксировать подтверждение человеком строкой (план Р, SR-5, SV-4): автор — подтвердивший человек,
    confirms_answer_id — исходный ответ, исходная строка не меняется. Сверка хэша исходной строки — внутри
    транзакции записи."""
    import recordings
    import review_answers
    import review_pack
    current = prepare_answer_confirmation(snapshot["recording_id"], snapshot["answer_ids"])
    if current != snapshot:
        raise core.CoreError("ответы изменились после запроса подтверждения")
    store = recordings.open_store()
    try:
        binding = recordings.document_binding(store, snapshot["recording_id"])
        path = binding["root"] / binding["paths"]["json"]
    finally:
        store.close()
    with recordings.operation_for_document(path, "human"):
        context = recordings.context_for_document(path)
        store, binding = recordings.open_for_document(path)
        try:
            recording_id = binding["recording_id"]

            def build(tx):
                state = review_answers.pack_state(tx, recording_id)
                if hashlib.sha256(_answer_confirmation_hash(state, snapshot["answer_ids"])).hexdigest() != \
                        snapshot["state_hash"]:
                    raise core.CoreError("ответы изменились после запроса подтверждения")
                targets = _unconfirmed_targets(state, snapshot["answer_ids"])
                rows = []
                for _aid, row in targets:
                    rows.append({key: row[key] for key in ("place_key", "place_uid", "pack_version", "card_rev",
                                                           "card_fp")} |
                                {"source": "local", "confirms_answer_id": row["answer_id"],
                                 "payload": {"kind": "confirm", "ts": review_answers.answer_now()}})
                return rows, {}

            store.submit_review_answers(recording_id, {"confirm": snapshot}, str(uuid.uuid4()), context, build=build)
        finally:
            store.close()
    return {"recording_id": snapshot["recording_id"], "confirmed": snapshot["answer_ids"]}


def list_conspect_conflicts(recording_id):
    import recordings
    import storage
    storage._uuid(recording_id)
    store = recordings.open_store()
    try:
        store.current_identity()
        return [dict(row) for row in store.db.execute(
            "SELECT f.conflict_id, f.conspect_id, c.name, f.revision, f.kind, f.relative_path, "
            "f.observed_hash, f.observed_size, (f.observed_bytes IS NOT NULL) AS preserved "
            "FROM conspect_conflicts f JOIN conspects c USING(conspect_id) "
            "WHERE c.recording_id=? AND f.resolution_operation_id IS NULL ORDER BY f.rowid",
            (recording_id,))]
    finally:
        store.close()


def list_document_conflicts(recording_id):
    import recordings
    import storage
    storage._uuid(recording_id)
    store = recordings.open_store()
    try:
        store.current_identity()
        return [dict(row) for row in store.db.execute(
            "SELECT conflict_id, document_revision, kind, relative_path, observed_hash, observed_size, "
            "(observed_bytes IS NOT NULL) AS preserved FROM document_conflicts "
            "WHERE recording_id=? AND resolution_operation_id IS NULL ORDER BY rowid", (recording_id,))]
    finally:
        store.close()


def failure_words(ex, recorded):
    """Причина сбоя для сообщения о решении или возврате: по-русски, без путей и без английского текста.

    recorded — решение или возврат уже в базе: тогда говорим, что программа допишет файл."""
    import recordings
    if isinstance(ex, recordings.JournalStop):
        return ("файлы свёртки менялись вне программы после прерванной записи (или повреждён журнал записи), и "
                "программа не продолжает сама. Повтор не поможет, и на экране конфликтов такого случая нет: нужно "
                "ручное восстановление файлов свёртки и журнала вне программы.")
    if isinstance(ex, OSError):
        words = ("с файлом или папкой не удалось работать (возможно, файл открыт в другой программе, защищён от "
                 "записи или недоступен). Закройте программы, где открыты файлы записи, и повторите действие ")
        if recorded:
            return (words + "позже: программа допишет файл при следующей записи (или запустите "
                    "sync_recording_documents).")
        return words + "позже."
    return explain_error(ex)


def _resolve_for_agent(scope, recording_id, conflict_id):
    """MCP: после подтверждения в окне заменить файл версией программы. Ответ и ошибки прежние;
    новое одно: если файла на месте нет, отказ до записи решения. Сбой до записи решения — «Конфликт не
    разрешён», после — «Решение записано, но файл ещё не обновлён» (решение уже в базе)."""
    import documents
    import recordings
    import storage
    if scope == "document":
        owner = "SELECT recording_id FROM document_conflicts WHERE conflict_id=?"
    else:
        owner = ("SELECT c.recording_id FROM conspect_conflicts f JOIN conspects c USING(conspect_id) "
                 "WHERE f.conflict_id=?")
    store = recordings.open_store()
    recorded = False
    try:
        store.current_identity()
        found = store.db.execute(owner, (conflict_id,)).fetchone()
        if found is None or found["recording_id"] != recording_id:
            raise core.CoreError("конфликт не найден для этой записи")
        row = _conflict_row(store, recording_id, conflict_id, scope)
        if _file_at(store, row, row["relative_path"])[0] == "missing":
            raise core.CoreError(_missing_text(row, "затем повторите."))
        extra = {}
        if not row["preserved"]:       # копии нет: закрыть можно, только если файл уже равен версии программы
            facts = _conflict_facts(store, row)
            if not facts["can_replace"]:
                raise core.CoreError(facts["reason"])
            extra = {"without_copy": True}
        if scope == "document":
            result = store.resolve_document_conflict(
                conflict_id, str(uuid.uuid4()), recordings.operation_context(store, "human"), **extra)
            recorded = True
            completed = recordings.materialize_recording(store, recording_id)
            failure = documents.unsynced(store, recording_id, result["document_revision"], completed)
            result["materialized"] = failure is None
            if failure is not None:       # решение принято, файл не дописан: исход словами, а не голое false
                result["outcome"], result["reason"] = failure.status, str(failure)
        else:
            result = store.resolve_conspect_conflict(
                conflict_id, str(uuid.uuid4()), recordings.operation_context(store, "human"), **extra)
            recorded = True
            completed = recordings.materialize_conspects(store, recording_id, conspect_id=result["conspect_id"])
            failure = recordings.conspect_unsynced(store, result["conspect_id"], result["revision"], completed)
            result["materialized"] = failure is None
            if failure is not None:       # решение принято, файл не дописан: исход словами, а не голое false
                result["outcome"], result["reason"] = failure.status, str(failure)
        return result
    except (OSError, ValueError, storage.StorageError) as ex:
        if recorded:
            raise core.CoreError("Решение записано, но файл ещё не обновлён: " + failure_words(ex, True)) from ex
        raise core.CoreError("Конфликт не разрешён: " + failure_words(ex, False)) from ex
    finally:
        store.close()


def resolve_document_conflict(recording_id, conflict_id):
    return _resolve_for_agent("document", recording_id, conflict_id)


def resolve_conspect_conflict(recording_id, conflict_id):
    return _resolve_for_agent("conspect", recording_id, conflict_id)


import core  # noqa: E402  (последним: core.py в конце загружает этот модуль)
