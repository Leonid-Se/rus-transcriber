"""Явная выгрузка сохранённой ревизии свёртки."""

import os
from contextlib import closing
from pathlib import Path

import documents
import paths
import recordings
import storage

FALLBACK = "conspect-exports"
_SERVICE_DATA = {
    FALLBACK, "groups", "jobs", "bench", "hypotheses", "confirm", "eval",
    "exports", "_deleted",
}


def _destination(store, chosen):
    if store.db.execute("SELECT locked FROM restore_guard WHERE id=1").fetchone()[0]:
        raise storage.Conflict("Сначала сопоставьте папки восстановленной базы.")
    if not chosen:
        folder = documents.checked_root(paths.DATA_DIR) / FALLBACK
    else:
        # Любая существующая папка, выбранная человеком (решение владельца 07.12.2026): корнем документов
        # не регистрируется; запись — только после его подтверждения.
        try:
            folder = documents.checked_root(chosen)
        except (OSError, ValueError) as exc:
            raise ValueError("Выберите существующую папку на локальном несъёмном диске: не сетевую, "
                             "не съёмную и без ссылок (junction, symlink) в пути.") from exc
    for parent in (folder, *folder.parents):
        if (parent == paths.HERE or os.path.lexists(parent / ".git")
                or parent.name.lower() in {".git", "db-backups", "rus-transcriber-db-backups", "voice-backups"}
                or parent.name.lower().startswith("_backup-")):
            raise ValueError("Эта папка программы, рабочей копии или резервов для выгрузки недоступна.")
    if chosen and folder.is_relative_to(paths.DATA_DIR):
        data_parts = folder.relative_to(paths.DATA_DIR).parts
        if not data_parts or data_parts[0].lower() in _SERVICE_DATA:
            raise ValueError("Выберите папку вне служебных каталогов данных.")
    if any(Path(row[0]).is_relative_to(folder) for row in store.db.execute("SELECT path FROM audio_places")):
        raise ValueError("Папка выгрузки содержит зарегистрированное место аудио.")
    if os.path.lexists(folder):
        try:
            folder = documents.checked_root(folder)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Папка «{folder}» — ссылка (junction, symlink) или не папка: "
                             "выгрузка в неё недоступна.") from exc
    return {"folder": str(folder), "fallback": not chosen}


def _copy_plan(store, saved, chosen, reason=None):
    target = _destination(store, chosen)
    return {**target, "reason": reason, "conspect_id": saved["conspect_id"], "revision": saved["revision"],
            "name": saved["name"], "json_hash": saved["json_hash"], "md_hash": saved["md_hash"]}


def prepare(ident, destination=None, *, revision=None, name=None):
    """Штатная выгрузка или предложение копии, привязанное к точным байтам и месту."""
    with closing(recordings.open_store(readonly=bool(destination))) as store:
        conspect_id = ident
        if name is not None:
            found = store.db.execute("SELECT conspect_id FROM conspects WHERE recording_id=? AND name=?",
                                     (ident, name)).fetchone()
            if found is None:
                raise ValueError(f"У этой записи нет сохранённой свёртки «{name}».")
            conspect_id = found["conspect_id"]
        saved = store.get_conspect(conspect_id, revision)
        if destination:
            return _copy_plan(store, saved, destination)
        if saved["revision"] != saved["current_revision"]:
            raise ValueError("Прежнюю ревизию можно выгрузить только в явно выбранную папку.")
        binding = recordings.document_binding(store, saved["recording_id"])
        try:
            binding["root"].stat()
            documents.checked_root(binding["root"])
            recordings.materialize_conspects(store, saved["recording_id"], conspect_id=conspect_id,
                                            retry_revision=saved["revision"])
            result = recordings.conspect_unsynced(store, conspect_id, saved["revision"])
            if result is not None:
                raise result
        except (FileNotFoundError, PermissionError) as exc:
            if getattr(exc, "winerror", None) in (32, 33) or store.db.execute(
                "SELECT 1 FROM conspect_outbox WHERE conspect_id=? AND revision<=? AND state='conflict'",
                (conspect_id, saved["revision"]),
            ).fetchone():
                raise
            return _copy_plan(store, saved, None, "Штатная папка или файл свёртки сейчас недоступны.")
        return {"state": "synced", "revision": saved["revision"],
                "json": str(binding["root"] / saved["json_relative"]),
                "md": str(binding["root"] / saved["md_relative"])}


def confirmation_lines(plan):
    lines = [f"Свёртка «{plan['name']}», ревизия {plan['revision']}", f"Папка: {plan['folder']}"]
    if plan["reason"]:
        lines.insert(0, plan["reason"])
    return lines


def publish(plan):
    """Вызывать после подтверждения человека. Повтор дописывает ту же пару."""
    with closing(recordings.open_store(readonly=True)) as store:
        saved = store.get_conspect(plan["conspect_id"], plan["revision"])
        fallback = plan["fallback"]
        current = _copy_plan(store, saved, None if fallback else plan["folder"], plan["reason"])
        if plan != current:
            raise storage.Conflict("Свёртка или папка изменились после подтверждения. Повторите выбор.")
        folder = Path(plan["folder"])
        stem = f"conspect-{plan['conspect_id']}-r{plan['revision']}.conspect"
        names = {kind: f"{stem}.{kind}" for kind in ("md", "json")}
        try:
            if fallback:
                folder.mkdir(exist_ok=True)
            documents.publish_conspect_copy(folder, [(name, saved[kind]) for kind, name in names.items()])
        except OSError as exc:
            raise storage.StorageError(f"Файлы не записаны полностью в «{folder}». "
                                       "Свёртка в базе. Повторите выгрузку в ту же папку "
                                       "или выберите другое место.") from exc
        return {"state": "exported", "revision": saved["revision"],
                **{kind: str(folder / name) for kind, name in names.items()}}
