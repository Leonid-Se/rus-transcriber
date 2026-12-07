"""Database preparation for installation and read-only db-init checks."""
import argparse
import json
import os
from pathlib import Path
import sqlite3

import buildinfo
import storage


def ordinary_data_path(data):
    data = storage.check_local_path(Path(data))
    if any(buildinfo.is_redirected_path(path) for path in (data, *data.parents)):
        raise ValueError(f"В пути к папке данных есть ссылка: {data}")
    if data.exists() and not data.is_dir():
        raise ValueError(f"Путь к папке данных занят файлом: {data}")
    return data


def check_empty(data):
    data = ordinary_data_path(data)
    if data.exists() and any(data.iterdir()):
        raise ValueError(f"Папка данных занята: {data}. Укажите новую или пустую папку.")
    return data


def create_store(data):
    data = check_empty(data)
    data.mkdir(parents=True, exist_ok=True)
    data = check_empty(data)
    db = data / "state.sqlite3"
    storage.initialize(db, initial_display_name="").close()
    verify_store(db, snapshot=True)
    return db


def verify_store(db, *, snapshot=False):
    if not db.is_file() or buildinfo.is_redirected_path(db):
        raise ValueError(f"База записей не найдена или путь является ссылкой: {db}. "
                         "Если база работала раньше, восстановите её из резерва (rt.py db-restore).")
    for suffix in ("-wal", "-shm"):
        if buildinfo.is_redirected_path(Path(str(db) + suffix)):
            raise ValueError("Служебный файл базы записей является ссылкой.")
    store = storage.open_snapshot_readonly(db) if snapshot else storage.open_store_readonly(db)
    try:
        store.current_identity()
    finally:
        store.close()


def report_for(data):
    db = Path(data) / "state.sqlite3"
    report = {"database": str(db), "check_only": True, "changed": []}
    try:
        verify_store(ordinary_data_path(data) / db.name)
    except (OSError, ValueError, sqlite3.Error, storage.StorageError) as ex:
        return dict(report, case="error", ok=False, message=f"База записей не готова: {ex}")
    return dict(report, case="ready", ok=True, recording_backend="sqlite",
                message=f"База записей v{storage.SCHEMA_VERSION} доступна: {db}.")


def db_init_cli(application, argv):
    parser = argparse.ArgumentParser(prog="rt.py db-init", description="Проверить существующую базу записей.")
    parser.add_argument("--check", action="store_true", help="проверить базу чтением")
    parser.parse_args(argv)
    try:
        data = buildinfo.application_data_directory(application)
    except (OSError, RuntimeError, ValueError) as ex:
        parser.exit(1, str(ex) + "\n")
    report = report_for(data)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if report["ok"] else 1
