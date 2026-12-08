"""Publish the Windows installation, resume a verified switch and prepare removal."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import sqlite3
from tempfile import NamedTemporaryFile
from uuid import uuid4

import buildinfo
from install_database import check_empty, create_store, ordinary_data_path, verify_store
import storage

ENVIRONMENT_INVENTORY = "environment-files.json"
RESERVED_ENVIRONMENT = re.compile(r"environment\.previous-[0-9a-f]{32}")
UNPUBLISHED_STORE = re.compile(r"state\.sqlite3\.incomplete-[0-9a-f]{32}(?:-wal|-shm|-journal)?")


def publish_root_files(source, target, old_files):
    for name in buildinfo.INSTALL_ROOT_FILES:
        src, dest = source / name, target / name
        expected = buildinfo.file_hash(src)
        if dest.exists() or buildinfo.is_redirected_path(dest):
            current = buildinfo.file_hash(dest)
            if current == expected:
                continue
            if current != old_files.get(name):
                raise ValueError(f"Изменённый файл в папке программы: {dest}")
        with NamedTemporaryFile(dir=target, delete=False) as staged:
            temp = Path(staged.name)
            try:
                with src.open("rb") as stream:
                    shutil.copyfileobj(stream, staged)
                staged.flush()
                os.fsync(staged.fileno())
            except BaseException:
                staged.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            if buildinfo.file_hash(temp) != expected:
                raise ValueError(f"Файл поставки изменился при копировании: {src}")
            if dest.exists():
                if buildinfo.file_hash(dest) != old_files.get(name):
                    raise ValueError(f"Файл установки изменился при копировании: {dest}")
                os.replace(temp, dest)
            else:
                os.link(temp, dest)
        finally:
            temp.unlink(missing_ok=True)


def retire_previous_application(target, old_files):
    previous = target / buildinfo.APP_PREVIOUS
    if buildinfo.is_redirected_path(previous):
        raise ValueError("Резервная папка app.old является ссылкой.")
    if not previous.is_dir():
        return
    for name in old_files:
        if name in buildinfo.INSTALL_ROOT_FILES:
            continue
        path = buildinfo.checked_delivery_path(previous, name)
        if path is not None and buildinfo.is_regular_file(path) and buildinfo.file_hash(path) == old_files[name]:
            path.unlink()
            _remove_empty_parents(path, previous)
    # User files were copied into the new app before the switch: their originals go once the copy is identical.
    # Bytecode of the old code goes with it.
    app = target / "app"
    for folder, _, names in os.walk(previous, followlinks=False):
        for name in names:
            path = Path(folder) / name
            copy = app / path.relative_to(previous)
            if buildinfo.is_bytecode(path.relative_to(previous).as_posix()) and buildinfo.is_regular_file(path):
                path.unlink()
                _remove_empty_parents(path, previous)
            elif (buildinfo.is_regular_file(path) and buildinfo.is_regular_file(copy)
                    and not any(buildinfo.is_redirected_path(item) for item in copy.parents if app in item.parents)
                    and buildinfo.file_hash(copy) == buildinfo.file_hash(path)):
                path.unlink()
                _remove_empty_parents(path, previous)
    try:
        previous.rmdir()
    except OSError as ex:
        # Keep documents and other files if they were never part of our delivery.
        if not any(previous.iterdir()):
            raise ex
        previous.rename(target / f"app-preserved-{uuid4().hex}")



SITE_PACKAGES = ".venv/Lib/site-packages/"


def _installed_by_pip(venv, found):
    """Files of site-packages that a RECORD of an installed package lists (the files pip put there), case-folded."""
    owned = set()
    for file in found:
        relative = file.relative_to(venv.parent).as_posix()
        pieces = relative.split("/")
        if (len(pieces) != 5 or not relative.startswith(SITE_PACKAGES) or pieces[4] != "RECORD"
                or not pieces[3].endswith(".dist-info")):
            continue
        try:
            with file.open(encoding="utf-8", newline="") as rows:
                names = [posixpath.normpath(row[0].replace("\\", "/")) for row in csv.reader(rows) if row]
        except (UnicodeDecodeError, csv.Error):
            continue  # an unreadable RECORD proves nothing: that package keeps all its files
        owned.update((SITE_PACKAGES + name).casefold() for name in names
                     if name != ".." and not name.startswith(("../", "/")))
    return owned


def _not_needed_by_the_program(relative, owned):
    """Environment files the program never reads (proof: ops reports/2026-12/2026-12-08-install-size-plan.md).

    In site-packages, only files a package RECORD lists: folders named exactly "tests" (no working module imports
    them; test/testing stay, torch imports torch.testing), ONNX conformance data, C++ headers and import libraries
    (only for building extensions and torch.compile, which the program does not use). The pip cache, which
    install.ps1 points into the program folder (PIP_CACHE_DIR): everything is installed by the time the inventory is
    written. Lost: test APIs of the packages and building PyTorch extensions."""
    pieces = relative.split("/")
    if pieces[:2] == ["cache", "pip"]:
        return True
    if pieces[:3] != [".venv", "Lib", "site-packages"] or relative.casefold() not in owned:
        return False
    package = pieces[3:]
    return ("tests" in package[:-1] or package[:4] == ["onnx", "backend", "test", "data"]
            or package[:2] in (["torch", "include"], ["openvino", "include"])
            or (package[:2] == ["torch", "lib"] and len(package) == 3 and package[2].lower().endswith(".lib")))


def _record_environment(target, record, journal):
    """Inventory of the private environment, after removing what the program never reads.

    The hash enters the journal before the file appears, and the file appears whole (link from a written
    temporary file): a recorded hash is the proof the file is ours. A retry replaces its own inventory after
    walking the environment again: pip runs again on a retry and may have changed it. The whole environment is
    walked and checked for links before anything is removed, the previous inventory included."""
    inventory = target / ENVIRONMENT_INVENTORY
    published = record.get("environment_inventory_sha256")
    previous = inventory.exists() or buildinfo.is_redirected_path(inventory)
    if previous and (published is None or not buildinfo.is_regular_file(inventory)
                     or buildinfo.file_hash(inventory) != published):
        raise ValueError("Перечень частной среды не подтверждён записью операции; сохранён без изменений.")
    runtime, venv = target / "runtime", target / ".venv"
    present = [component for component in (runtime, venv) if component.exists() or buildinfo.is_redirected_path(component)]
    if not present:
        return None
    if len(present) != 2 or any(not item.is_dir() or buildinfo.is_redirected_path(item) for item in present):
        raise ValueError("Неполная пара частной среды.")

    def read_error(error):
        raise error

    for relative in ("cache/pip", "cache/runtime-dl"):
        folder = target / relative
        if any(buildinfo.is_redirected_path(path) for path in (folder, folder.parent)):
            raise ValueError("Штатная папка кэша является ссылкой.")
        if folder.is_dir():
            present.append(folder)
    found = []
    for component in present:
        for folder, dirs, names in os.walk(component, followlinks=False, onerror=read_error):
            parent = Path(folder)
            if any(buildinfo.is_redirected_path(parent / name) for name in (*dirs, *names)):
                raise ValueError("В составе частной среды обнаружена ссылка.")
            found.extend(parent / name for name in names if parent / name != runtime / "runtime-info.json")
    owned = _installed_by_pip(venv, found)
    if previous:
        # Ours by the journal hash; it goes before the new hash enters the journal, so a break leaves no mismatch.
        inventory.unlink()
    files, emptied, checked = {}, set(), {target: True}

    def ordinary(folder):
        if folder not in checked:
            checked[folder] = ordinary(folder.parent) and not buildinfo.is_redirected_path(folder)
        return checked[folder]

    for file in found:
        relative = file.relative_to(target).as_posix()
        if not _not_needed_by_the_program(relative, owned):
            files[relative] = buildinfo.file_hash(file)
            continue
        if not ordinary(file.parent) or not buildinfo.is_regular_file(file):
            raise ValueError("В составе частной среды обнаружена ссылка.")
        file.unlink()
        emptied.add(file.parent)
    for folder in sorted(emptied, key=lambda path: len(path.parts), reverse=True):
        _remove_empty_parents(folder / "-", target / "cache" if folder.is_relative_to(target / "cache") else venv)
    content = json.dumps({"schema": 1, "files": files}).encode("utf-8")
    published = hashlib.sha256(content).hexdigest()
    record["environment_inventory_sha256"] = published
    buildinfo.write_operation_record(journal, record, replace=True)
    with NamedTemporaryFile(dir=target, prefix=ENVIRONMENT_INVENTORY + ".", suffix=".tmp", delete=False) as staged:
        temp = Path(staged.name)
        try:
            staged.write(content)
            staged.flush()
            os.fsync(staged.fileno())
        except BaseException:
            staged.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.link(temp, inventory)
    finally:
        temp.unlink(missing_ok=True)
    return published


def _environment_files(target, manifest):
    expected = manifest.get("environment_inventory_sha256")
    if expected is None:
        return {}
    inventory = target / ENVIRONMENT_INVENTORY
    if (not buildinfo.is_regular_file(inventory) or inventory.stat().st_size > 32_000_000
            or buildinfo.file_hash(inventory) != expected):
        raise ValueError("Перечень частной среды не соответствует паспорту.")
    data = json.loads(inventory.read_text(encoding="utf-8"))
    if data.get("schema") != 1 or not isinstance(data.get("files"), dict):
        raise ValueError("Повреждён перечень частной среды.")
    files = data["files"]
    for name in files:
        pieces = name.split("/")
        component = len(pieces) >= 2 and pieces[0] in ("runtime", ".venv")
        cache = len(pieces) >= 3 and pieces[0] == "cache" and pieces[1] in ("pip", "runtime-dl")
        if (not (component or cache) or ":" in name or "\\" in name
                or any(part in ("", ".", "..") or part.endswith((".", " ")) for part in pieces)
                or not isinstance(files[name], str) or not buildinfo.HASH.fullmatch(files[name])):
            raise ValueError("Недопустимый файл в перечне частной среды.")
    return files


def _remove_empty_parents(path, stop):
    parent = path.parent
    while parent != stop:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def retire_reserved_environments(target, keep=None):
    """Remove environment pairs reserved by earlier runtime changes, except keep (the one just reserved).

    One previous pair is kept until the next successful update (install-layout plan). Only files of the
    reserve's own inventory with a matching hash, the installer's runtime-info.json and emptied folders are
    removed; anything else stays and is reported."""
    kept = []
    for folder in sorted(target.iterdir()):
        if not RESERVED_ENVIRONMENT.fullmatch(folder.name) or folder.name == keep:
            continue
        try:
            if buildinfo.is_redirected_path(folder) or not folder.is_dir():
                raise ValueError("not an ordinary folder")
            inventory = folder / ENVIRONMENT_INVENTORY
            files = {}
            if buildinfo.is_regular_file(inventory):
                data = json.loads(inventory.read_text(encoding="utf-8"))
                files = data.get("files") if data.get("schema") == 1 and isinstance(data.get("files"), dict) else {}
            for name, digest in files.items():
                pieces = name.split("/") if isinstance(name, str) else []
                if (len(pieces) < 2 or pieces[0] not in ("runtime", ".venv") or ":" in name or "\\" in name
                        or any(part in ("", ".", "..") for part in pieces)):
                    continue
                path = folder.joinpath(*pieces)
                if (any(buildinfo.is_redirected_path(item) for item in (path, *path.parents) if folder in item.parents)
                        or not buildinfo.is_regular_file(path) or buildinfo.file_hash(path) != digest):
                    continue
                path.unlink()
                _remove_empty_parents(path, folder)
            info = folder / "runtime" / "runtime-info.json"
            if buildinfo.is_regular_file(info) and not buildinfo.is_redirected_path(info.parent):
                try:
                    if json.loads(info.read_text(encoding="utf-8")).get("by") == "install.ps1":
                        info.unlink()
                        _remove_empty_parents(info, folder)
                except ValueError:
                    pass
            if files and not any(path.is_file() for path in folder.rglob("*") if path != inventory):
                inventory.unlink()
            for item in sorted(folder.rglob("*"), key=lambda path: len(path.parts), reverse=True):
                if item.is_dir() and not buildinfo.is_redirected_path(item):
                    try:
                        item.rmdir()
                    except OSError:
                        pass
            folder.rmdir()
        except (OSError, ValueError):
            kept.append(str(folder))
    return kept


def _publish_new_store(data, record, journal):
    """Database of a clean installation. The intent enters the journal before creation, when the data folder has
    just been checked empty and the program cannot start (open journal): under it state.sqlite3 and the
    unpublished names of storage.initialize are this installation's, and a retry completes or adopts them."""
    db = data / "state.sqlite3"
    if "database_sha256" in record:
        if not buildinfo.is_regular_file(db) or record["database_sha256"] != buildinfo.file_hash(db):
            raise ValueError(f"Нельзя подтвердить, что база {db} создана этой установкой.")
        verify_store(db, snapshot=True)
        return
    if not record.get("database_pending"):
        check_empty(data)
        record["database_pending"] = True
        buildinfo.write_operation_record(journal, record, replace=True)
    elif data.is_dir():
        for item in data.iterdir():
            if UNPUBLISHED_STORE.fullmatch(item.name) and buildinfo.is_regular_file(item):
                item.unlink()
    if buildinfo.is_regular_file(db):
        verify_store(db, snapshot=True)
    else:
        db = create_store(data)
    record["database_sha256"] = buildinfo.file_hash(db)
    buildinfo.write_operation_record(journal, record, replace=True)


def publish_installation(source, target, data, *, copy_only=False, keep_stale=False):
    source, target = buildinfo.checked_installation_paths(source, target)
    data = ordinary_data_path(buildinfo.checked_data_binding(target, data))
    journal = target / buildinfo.INSTALL_OPERATION
    old = buildinfo.read_install_manifest(target)
    current_files = old["files"] if old and old.get("layout") == buildinfo.INSTALL_LAYOUT else {}
    wanted_root = {name: buildinfo.file_hash(source / name) for name in buildinfo.INSTALL_ROOT_FILES}
    record = None
    if journal.exists() or buildinfo.is_redirected_path(journal):
        if not buildinfo.is_regular_file(journal) or journal.stat().st_size > 2_000_000:
            raise ValueError("Повреждена запись операции установки.")
        record = json.loads(journal.read_text(encoding="utf-8"))
        if (record.get("schema") != 1 or Path(record["target_dir"]) != target
                or Path(record["data_dir"]) != data):
            raise ValueError("Запись операции не соответствует путям установки.")
    if record is None or record.get("action") == "prepare-app":
        if record is not None and (Path(record["source_dir"]) != source or record.get("copy_only") != copy_only):
            raise ValueError("Повторите подготовку из той же поставки и в том же режиме.")
        if not current_files and not copy_only:
            check_empty(data)
        elif current_files and Path(old["data_dir"]) != data:
            raise ValueError("Папка данных отличается от пути в паспорте установки.")
        buildinfo.begin_application_switch(source, target, data, bootstrap=True, preparation=record, keep_stale=keep_stale)
        record = json.loads(journal.read_text(encoding="utf-8"))
    expected = buildinfo.application_file_hashes(source)
    if (record.get("schema") != 1 or record.get("action") != "switch-app"
            or Path(record["target_dir"]) != target or Path(record["data_dir"]) != data):
        raise ValueError("Запись операции не соответствует путям установки.")
    if record.get("application_sha256") != buildinfo.payload_hash(expected):
        raise buildinfo.DeliveryChanged("Поставка отличается от той, с которой начата прерванная установка.")
    buildinfo.resume_application_switch(target, record, expected)
    if "root_files" not in record:
        record["root_files"] = wanted_root
        record["copy_only"] = copy_only
        record["previous_files"] = current_files
        buildinfo.write_operation_record(journal, record, replace=True)
    if record.get("root_files") != wanted_root or record.get("copy_only") != copy_only:
        raise ValueError("Состав корневых файлов или режим изменился после начала установки.")
    if not copy_only and record["previous_manifest_sha256"] is None:
        _publish_new_store(data, record, journal)
    environment_sha = old.get("environment_inventory_sha256") if old else None
    if not copy_only:
        if record.get("reserved_runtime") or record["previous_manifest_sha256"] is None:
            environment_sha = _record_environment(target, record, journal)
        elif environment_sha is not None:
            _environment_files(target, old)
    if record.get("reserved_runtime") and not record.get("environment_ready"):
        record["environment_ready"] = True
        buildinfo.write_operation_record(journal, record, replace=True)
    publish_root_files(source, target, record["previous_files"])
    summary = buildinfo.write_manifest(source, target, data_dir=data, environment_sha256=environment_sha)
    # By the journal, not by the passport: a break after the new passport must not leave app.old behind.
    retire_previous_application(target, record["previous_application_files"])
    journal.unlink()
    if not copy_only:
        kept = retire_reserved_environments(target, keep=record.get("reserved_runtime"))
        if kept:
            summary["kept_previous_environments"] = kept
    return summary


def check_installed_application(source, target, data, *, copy_only=False):
    data = ordinary_data_path(buildinfo.checked_data_binding(target, data))
    manifest = buildinfo.read_install_manifest(target)
    if (not manifest or manifest.get("layout") != buildinfo.INSTALL_LAYOUT
            or Path(manifest["data_dir"]) != data):
        raise ValueError("Паспорт, папка данных или состав установки не прошли проверку.")
    new = buildinfo.application_file_hashes(source)
    installed = buildinfo.check_update_payload(target, manifest, new)
    db = data / "state.sqlite3"
    if not copy_only and (db.exists() or buildinfo.is_redirected_path(db)):
        if not buildinfo.is_regular_file(db):
            raise ValueError("База установленной копии не является обычным файлом.")
        for suffix in ("-wal", "-shm"):
            if buildinfo.is_redirected_path(Path(str(db) + suffix)):
                raise ValueError("Служебный файл базы является ссылкой.")
        store = storage.open_immutable_snapshot(db)
        try:
            if store.journal_ignored:
                raise ValueError("У базы остался журнал незавершённых записей. Сначала проверьте её в программе.")
            store.current_identity()
        finally:
            store.close()
    return describe_update(target, manifest["files"], installed, new)


def describe_update(target, old, installed, new):
    replacement = {name.casefold() for name in new}
    registered = {name.casefold(): name for name in old}
    stale = []
    preserved = []

    def read_error(error):
        raise error

    app = target / "app"
    for folder, dirs, names in os.walk(app, followlinks=False, onerror=read_error):
        parent = Path(folder)
        for child in (*dirs, *names):
            if buildinfo.is_redirected_path(parent / child):
                raise ValueError(f"В папке приложения обнаружена ссылка: {parent / child}")
        for child in names:
            relative = (parent / child).relative_to(app).as_posix()
            if buildinfo.is_bytecode(relative):
                continue
            previous = registered.get(relative.casefold())
            if previous is None and relative.casefold() in replacement:
                raise ValueError(f"Файл пользователя совпадает с файлом новой поставки: {relative}")
            if previous is None or old[previous] != installed.get(previous):
                preserved.append(relative)
            elif relative.casefold() not in replacement:
                stale.append(relative)
    return {"stale": sorted(stale), "preserved": sorted(preserved)}


def uninstall_report(target, data):
    """Files of the passport and the environment inventory present in the installation, with their recorded hashes.

    Contents are not hashed here: install.ps1 compares each app file with its recorded hash right before deleting
    it, so a changed one stays; .venv, runtime and cache are the installer's own files and go by the inventory."""
    target = target.absolute()
    data = ordinary_data_path(buildinfo.checked_data_binding(target, data))
    if (not target.is_dir() or any(buildinfo.is_redirected_path(p) for p in (target, *target.parents))
            or any((p / ".git").exists() or buildinfo.is_redirected_path(p / ".git") for p in (target, *target.parents))):
        raise ValueError("Папка программы непригодна для удаления.")
    passport_path = target / buildinfo.MANIFEST
    manifest = buildinfo.read_install_manifest(target)
    if not manifest or manifest.get("layout") != buildinfo.INSTALL_LAYOUT or Path(manifest["data_dir"]) != data:
        raise ValueError("Нужен подтверждённый паспорт этой установки.")
    if (target / buildinfo.INSTALL_OPERATION).exists() or buildinfo.is_redirected_path(target / buildinfo.INSTALL_OPERATION):
        raise ValueError("Сначала завершите предыдущую операцию с этой установкой.")
    app = target / "app"
    if buildinfo.is_redirected_path(app):
        raise ValueError("Папка приложения является ссылкой.")
    removable = {}
    for name, digest in manifest["files"].items():
        path = target / name if name in buildinfo.INSTALL_ROOT_FILES else buildinfo.checked_delivery_path(app, name)
        if path is not None and buildinfo.is_regular_file(path):
            removable[path.relative_to(target).as_posix()] = digest
    for name, digest in _environment_files(target, manifest).items():
        path = target / name
        if (not any(buildinfo.is_redirected_path(parent) for parent in path.parents if target in parent.parents)
                and buildinfo.is_regular_file(path)):
            removable[name] = digest
    return {"files": removable, "manifest_sha256": buildinfo.file_hash(passport_path)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--copy-only", action="store_true")
    parser.add_argument("--keep-stale", action="store_true")
    uninstall = parser.add_mutually_exclusive_group()
    uninstall.add_argument("--check-update", action="store_true")
    uninstall.add_argument("--uninstall-report", action="store_true")
    args = parser.parse_args()
    try:
        if args.check_update:
            summary = check_installed_application(args.source, args.target, args.data_dir, copy_only=args.copy_only)
        elif args.uninstall_report:
            summary = uninstall_report(args.target, args.data_dir)
        else:
            if args.source is None:
                parser.error("--source is required for installation")
            summary = publish_installation(args.source, args.target, args.data_dir,
                                           copy_only=args.copy_only, keep_stale=args.keep_stale)
    except buildinfo.DeliveryChanged as exc:
        parser.exit(buildinfo.EXIT_DELIVERY_CHANGED, f"Установка не завершена: {exc}\n")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, storage.StorageError) as exc:
        parser.exit(1, f"Установка не завершена: {exc}\n")
    if not args.uninstall_report:
        summary = {key: value for key, value in summary.items() if key not in ("files", "data_dir", "target_dir")}
    print(json.dumps(summary))
