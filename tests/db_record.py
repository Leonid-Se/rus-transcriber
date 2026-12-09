"""Синтетическая запись в базе для тестов (У-2а): тесты, которые раньше писали стенограмму файлом без базы
(файловый режим по умолчанию), готовят её штатным путём программы — фиксация результата в базе и выпуск
файлов стенограммы рядом с синтетическим аудио.

Режим хранения выбирается не умолчанием, а самой записью: документ, зарегистрированный в базе, открывается
через `recordings.open_for_document`. Поэтому тест проходит и до,
и после смены умолчания (У-2б).

База — своя у каждого теста, в отдельной временной папке: на время теста `paths.STATE_DB` подменяется (как в
`test_answer_outcomes.answer_files`), база папки данных не создаётся
(`test_recordings.test_default_state_database_path_is_declared_not_created`). Если тест уже подменил
`paths.STATE_DB` сам, запись идёт в его базу."""
import copy
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import paths  # noqa: E402
import recordings  # noqa: E402

_DEFAULT_DB = paths.STATE_DB            # путь базы папки данных до подмен тестами


def isolate(test):
    """База теста: прежняя подмена теста, иначе своя временная папка с подменой до конца теста (папка записи
    может жить меньше теста — `with TemporaryDirectory()` внутри него)."""
    if paths.STATE_DB != _DEFAULT_DB:
        return paths.STATE_DB
    folder = Path(tempfile.mkdtemp(prefix="db-record-"))
    test.addCleanup(shutil.rmtree, folder, ignore_errors=True)
    db = folder / "state.sqlite3"
    patcher = mock.patch.object(paths, "STATE_DB", db)
    patcher.start()
    test.addCleanup(patcher.stop)          # снимается раньше удаления папки (обратный порядок)
    return db


def open_db(db=None):
    """Store по пути базы (по умолчанию — база папки данных теста); нет файла — создаётся штатно."""
    db = Path(db or paths.STATE_DB)
    if db.is_file():
        return recordings.open_store(db)
    db.parent.mkdir(parents=True, exist_ok=True)
    return recordings.initialize_store(db, display_name="Тест")


def with_place_uids(data):
    """Код появления места (план Р, 2.0) у мест синтетической стенограммы — как его ставит обработка
    (`words.py`, `worker.py`): тест, который пишет снимок разбора сам, получает его здесь. -> data"""
    for place in data.get("review") or []:
        if isinstance(place, dict):
            place.setdefault("place_uid", str(uuid.uuid4()))
    return data


def answer_for(json_path, answer):
    """Ответ теста с кодом места из пакета — то, что отправитель берёт из показанной карточки
    (SV-1); поля, заданные тестом, остаются. -> новый словарь ответа"""
    import review_pack
    man = review_pack.manifest(json_path) or {}
    item = next((it for it in man.get("items") or [] if it.get("id") == answer.get("id")), None)
    out = dict(answer)
    if item is not None:
        out.setdefault("place_uid", item.get("place_uid"))
    return out


def participant_of(json_path):
    """Код пользователя установки — участник, которого страница выбирает по умолчанию (Р4)."""
    import review_pack
    return review_pack.participants(json_path)[1]


def answers_for(json_path, answers):
    """Список ответов теста с кодами мест из пакета (см. answer_for); не список — как есть (проверка отказа)."""
    if not isinstance(answers, list):
        return answers
    return [answer_for(json_path, a) if isinstance(a, dict) else a for a in answers]


def new_record(test, data, folder, name="x", *, actor="model"):
    """Записать `data` новой записью базы теста `test` рядом с синтетическим аудио `folder/<name>.wav`.

    Возвращает (json_path, md_path, recording_id). `data["file"]` заменяется путём синтетического аудио:
    запись в базе привязана к нему. Папка `folder` должна существовать."""
    folder = Path(folder)
    audio = folder / f"{name}.wav"
    if not audio.exists():
        audio.write_bytes(b"synthetic " + uuid.uuid4().hex.encode())
    data = with_place_uids(copy.deepcopy(data))
    data["file"] = str(audio)
    layout = recordings.document_layout(audio)
    layout["root"].mkdir(exist_ok=True)
    store = open_db(isolate(test))
    try:
        root_id, targets = recordings.prepare_new_layout(store, layout["root"], layout["paths"])
        rid = str(uuid.uuid4())
        recordings.commit_worker_result(
            store, data, audio, root_id, recordings.operation_context(store, actor),
            recording_id=rid, operation_id=str(uuid.uuid4()),
            generated_at="2026-11-27T00:00:00Z", document_paths=targets)
        recordings.materialize_recording(store, rid)
    finally:
        store.close()
    return layout["root"] / targets["json"], layout["root"] / targets["md"], rid


def is_db_document(json_path):
    """Документ зарегистрирован в базе папки данных теста."""
    store, binding = recordings.open_for_document(os.fspath(json_path), readonly=True)
    store.close()
    return binding is not None


def put(json_path, data):
    """Заменить содержимое записи на `data` новой ревизией поверх текущей — то, чем в файловом режиме было
    переписывание `*.transcript.json` тестом. ID записи, ревизии и путь аудио берутся из текущей записи."""
    import transcript
    current = transcript.load(json_path)
    data = with_place_uids(copy.deepcopy(data))
    data.update({k: current.get(k) for k in ("recording_id", "source_revision", "review_revision", "file")})
    transcript.save(data, json_path)


def set_pack(json_path, manifest, answers=None):
    """Пакет карточек записи в базе: manifest (с version, по умолчанию "v1") и ответы {id: ответ} — то, чем в
    файловом режиме были `<имя>.review/manifest.json` и `answers.json`, написанные тестом. Пишется тем же
    путём, что собирает пакет программа (`review_pack._write_answers`, состояние пакета одной записью):
    версии стенограммы берутся из базы."""
    import review_pack
    import transcript
    data = transcript.load(json_path)
    manifest = dict(manifest)
    manifest.setdefault("version", "v1")
    # как у собранного пакета: к какой записи и версии стенограммы он относится (иначе ответы не применяются)
    manifest.setdefault("recording_id", data.get("recording_id"))
    manifest.setdefault("source_revision", data.get("source_revision"))
    manifest["items"] = [{"t": it.get("t1", 0.0), **it} for it in manifest.get("items") or []]   # время места, как у build
    # код места карточки — из снимка разбора, как у собранного пакета (план Р, 2.0)
    uids = {p.get("id"): p.get("place_uid") for p in data.get("review") or [] if isinstance(p, dict)}
    for it in manifest["items"]:
        it.setdefault("place_uid", uids.get(it.get("id")) or str(uuid.uuid4()))
    current = review_pack._read_answers(json_path, {})
    review_pack._write_answers(json_path, {
        "_expected_versions": current["_expected_versions"], "version": manifest["version"],
        "manifest": manifest})
    # ответы — строками review_answers (блок Р), каждый своим источником, как их сохранила бы программа
    for aid, answer in (answers or {}).items():
        answer = dict(answer, id=aid)
        answer.setdefault("version", manifest["version"])
        source = answer.pop("source", None)
        source = source if source in ("cloud", "import") else "local"
        human = answer.pop("actor_kind", "human" if source == "local" else "unknown") == "human"
        review_pack.add_answers(json_path, [answer_for(json_path, answer)], source,
                                trusted_actor="human" if human else "unknown")


def answer(json_path, aid, source="local", **fields):
    """Ответ теста на карточку пакета записи — строкой review_answers, как его сохранила бы страница (человек)
    или облако. Заменяет прежнюю правку `answers_state(...)["answers"][rN]` с `_write_answers`."""
    import review_pack
    man = review_pack.manifest(json_path) or {}
    row = {"id": aid, "version": man.get("version"), **fields}
    return review_pack.add_answers(json_path, [answer_for(json_path, row)], source,
                                   trusted_actor="human" if source == "local" else "unknown")


def set_undo_snapshot(json_path, aid, snapshot):
    """Подменить снимок отмены действующего решения места (сценарии «снимок прежнего формата»): снимок хранится в
    строке решения review_decisions (план Р), а не в состоянии пакета. None — решение без снимка."""
    import json
    import review_answers
    store, binding = recordings.open_for_document(os.fspath(json_path))
    try:
        did = review_answers.pack_state(store, binding["recording_id"])["in_force"][aid]
        with store._transaction():
            store.db.execute("UPDATE review_decisions SET undo_snapshot=? WHERE decision_id=?",
                             (None if snapshot is None else json.dumps(snapshot, ensure_ascii=False), did))
    finally:
        store.close()


def confirm_answer(json_path, aid):
    """Подтверждение человеком последнего ответа места без автора (облако, импорт) — строкой подтверждения, как
    confirm_review_answers по кнопке (план Р, SV-4). Заменяет прежнюю запись confirmation_context в ответ."""
    import core_conflicts
    import review_answers
    store, binding = recordings.open_for_document(os.fspath(json_path))
    try:
        rid = binding["recording_id"]
        rows = review_answers.pack_state(store, rid)["_answer_rows"]
    finally:
        store.close()
    row = [r for r in rows if r["place_key"] == aid and r["author_kind"] != "human" and r["state"] == "submitted"
           and not r.get("confirms_answer_id")][-1]
    core_conflicts.confirm_review_answers(core_conflicts.prepare_answer_confirmation(rid, [row["answer_id"]]))
    return row["answer_id"]


def restore_pack(json_path, state):
    """Вернуть состояние пакета, прочитанное ранее `review_pack.answers_state` (после правок теста): версии
    стенограммы берутся из базы сейчас."""
    import review_pack
    current = review_pack._read_answers(json_path, {})
    review_pack._write_answers(json_path, {**state, "_expected_versions": current["_expected_versions"]})


def set_manifest(json_path, manifest):
    """Заменить manifest пакета, не трогая ответы (правка карточек тестом)."""
    import review_pack
    state = review_pack.answers_state(json_path)
    state["manifest"] = manifest
    review_pack._write_answers(json_path, state)


# Пустая синтетическая стенограмма: тестам, которым нужна только зарегистрированная запись (пути и блокировка).
EMPTY = {"file": "x", "duration": "00:00:02", "speakers": [], "segments": []}
