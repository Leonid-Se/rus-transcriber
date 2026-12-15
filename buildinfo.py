"""Build identity without importing the application or disclosing local paths.

The install manifest is diagnostic provenance, not a cryptographic signature.
VERSION remains a literal in server.py; data schema versions are independent.
"""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile

MANIFEST = "build-info.json"
INSTALL_OPERATION = "install-operation.json"
INSTALL_LAYOUT = 1
APP_STAGE = "app.new"
APP_PREVIOUS = "app.old"
INSTALL_ROOT_FILES = ("install.ps1", "install-runtime.psm1", "runtime-versions.json",
                      "requirements-lock-windows.txt", "models-lock.json")
# Top-level program files are taken by suffix, so a new module needs no list entry here
# or in install.ps1. Service scripts belong in tools/, not in the repository root.
PROGRAM_SUFFIXES = (".py", ".html", ".tsv")
FIXED_ROOT_FILES = ("README.md",) + INSTALL_ROOT_FILES
# ASCII only: install.ps1 reads the list from the console, whatever its code page.
ROOT_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
DOC_FILES = (
    "docs/model-download-certificate.md", "docs/2026-11-17-p3-workflow-handoff.md",
    "docs/2026-11-17-p4-opencode-openai-handoff.md", "docs/2026-11-17-p5-screen-handoff.md",
    "docs/guide-install.md", "docs/guide-usage.md", "docs/guide-processing.md", "docs/guide-cards.md",
    "docs/guide-voices.md", "docs/guide-data.md", "docs/guide-settings.md", "docs/guide-tests.md",
    "docs/guide-mcp-clients.md",
)
SUPPORT_DIRS = ("tools", "tests", "examples")
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
HASH = re.compile(r"[0-9a-f]{64}")
EXIT_DELIVERY_CHANGED = 3  # install.ps1 explains it: a retry must use the delivery the installation began with


class DeliveryChanged(ValueError):
    """A retry of an interrupted installation from a delivery other than the one it began with."""


def is_bytecode(relative):
    """Python's own cache beside the code (the server runs without -B): never a user file, it goes with the code."""
    return "__pycache__" in relative.split("/") or relative.endswith((".pyc", ".pyo"))


def _link(path):
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _git(here, *args):
    try:
        p = subprocess.run(["git", "--no-optional-locks", "-C", str(here), *args],
                           capture_output=True, text=True, encoding="utf-8", timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.stdout.strip() if p.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def release(here):
    try:
        tree = ast.parse((Path(here) / "server.py").read_text(encoding="utf-8"))
        value = next(ast.literal_eval(n.value) for n in tree.body
                     if isinstance(n, ast.Assign) and any(
                         isinstance(t, ast.Name) and t.id == "VERSION" for t in n.targets))
        return value if isinstance(value, str) else None
    except (OSError, SyntaxError, ValueError, StopIteration):
        return None


def file_hash(path):
    if not is_regular_file(path):
        raise ValueError("delivery entry is not a regular file")
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def root_files(here):
    """Program files at the top level only (never recursive), sorted.

    Hidden or non-ASCII names and transcripts (*.transcript.*, kept out by .gitignore)
    are not program files. A link with a program name is returned, so hashing or
    --list-root refuses it instead of silently shipping less.
    """
    names = []
    for path in Path(here).iterdir():
        name = path.name
        if not ROOT_NAME.fullmatch(name) or ".transcript." in name.lower():
            continue
        if not (name.lower().endswith(PROGRAM_SUFFIXES) or name in FIXED_ROOT_FILES):
            continue
        if _link(path) or path.is_file():
            names.append(name)
    return tuple(sorted(names))


def delivery_hashes(here, root=None, *, include=None):
    """Only the agreed installation payload; never traverse worktrees or data.

    root limits top-level program files to these names: an installation keeps root
    files the delivery does not ship, and they are neither hashed nor reported.
    """
    here = Path(here)
    names = [n for n in root_files(here) if root is None or n in root]
    docs = here / "docs"
    if is_redirected_path(docs):
        raise ValueError("linked delivery directory")
    names += [n for n in DOC_FILES if (here / n).is_file() or is_redirected_path(here / n)]
    def read_error(error):
        raise error

    for sub in SUPPORT_DIRS:
        base = here / sub
        if is_redirected_path(base):
            raise ValueError("linked delivery directory")
        if not base.is_dir():
            continue
        for root, dirs, files in os.walk(base, followlinks=False, onerror=read_error):
            parent = Path(root)
            if any(is_redirected_path(parent / d) for d in dirs):
                raise ValueError("linked delivery directory")
            dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
            names.extend((parent / n).relative_to(here).as_posix()
                         for n in files if not n.endswith((".pyc", ".pyo")) and not n.startswith("."))
    return {n: file_hash(here / n) for n in sorted(names) if include is None or n in include}


def payload_hash(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_install_manifest(here):
    try:
        p = Path(here) / MANIFEST
        if _link(p) or p.stat().st_size > 2_000_000:
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        files = data["files"]
        if data["schema"] != 1 or not isinstance(files, dict) or not files:
            return None
        # Never read a path supplied by the manifest: compare with our own inventory.
        if any(not isinstance(k, str) or not isinstance(v, str) or not HASH.fullmatch(v)
               for k, v in files.items()):
            return None
        if "layout" in data:
            if type(data["layout"]) is not int or data["layout"] != INSTALL_LAYOUT:
                return None
            target = Path(data["target_dir"])
            if not target.is_absolute() or target != Path(os.path.abspath(here)):
                return None
            checked_data_binding(Path(here), data.get("data_dir"))
        elif "data_dir" in data:
            return None
        if data.get("commit") is not None and not SHA.fullmatch(str(data["commit"])):
            return None
        if data.get("source_state") not in ("clean", "dirty", "unknown"):
            return None
        if data.get("payload_sha256") != payload_hash(files):
            return None
        return data
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _inactive_application(here):
    if here.name.casefold() not in (APP_STAGE, APP_PREVIOUS):
        return False
    if any((here.parent / name).exists() or is_redirected_path(here.parent / name)
           for name in (MANIFEST, INSTALL_OPERATION)):
        return True
    # A separate Git checkout or unpacked source delivery can have the same directory name.
    git = here / ".git"
    source = not is_redirected_path(git) and (git.is_file() or git.is_dir())
    return not source and not is_regular_file(here / "install.ps1")


def windows_venv_python(program):
    return Path(program) / ".venv" / "Scripts" / "python.exe"


def venv_python(program):
    if os.name == "nt":
        return windows_venv_python(program)
    return Path(program) / ".venv" / "bin" / "python"


def installation_root(here):
    """Return the program root for a clone, a staged app, or an installed app."""
    here = Path(here)
    if _inactive_application(here):
        return here.parent
    if here.name.casefold() == "app" and not (here / ".git").exists():
        root = here.parent
        markers = ("install.ps1", MANIFEST, INSTALL_OPERATION)
        if any((root / name).exists() or is_redirected_path(root / name) for name in markers):
            return root
    return here


def application_dir(root):
    """Папка кода программы: app в установленной раскладке, сам корень в клоне."""
    app = Path(root) / "app"
    return app if (app / "paths.py").is_file() else Path(root)


def program_command(script, root=None):
    """Команда запуска модуля программы для человека, с абсолютными путями: выполняется из любой папки.
    В установленной копии — её частный Python и модуль в app, в клоне — python окружения разработчика."""
    base = installation_root(Path(root) if root is not None else Path(__file__).resolve().parent)
    app = application_dir(base)
    if os.name != "nt":
        python = sys.executable if app == base else str(venv_python(base))
        return f'{shlex.quote(python)} {shlex.quote(str(app / script))}'
    if app == base:
        return f'python "{app / script}"'
    return f'& "{base / ".venv" / "Scripts" / "python.exe"}" "{app / script}"'



def program_hint(script, args="", root=None):
    """Команда запуска модуля для текста подсказки человеку, с названием терминала."""
    command = program_command(script, root) + (f" {args}" if args else "")
    terminal = "PowerShell" if os.name == "nt" else "терминале"
    return f"в {terminal}: `{command}`"


def installed_file_hashes(root, files):
    app = root / "app"
    if is_redirected_path(app) or not app.is_dir():
        raise ValueError("invalid application directory")
    result = delivery_hashes(app, include=files)
    for name in INSTALL_ROOT_FILES:
        if name in files and is_regular_file(root / name):
            result[name] = file_hash(root / name)
    return result


def checked_data_binding(root, data_dir):
    if not isinstance(data_dir, (str, Path)) or not Path(data_dir).is_absolute():
        raise ValueError("installation requires an absolute data directory")
    target, data = Path(os.path.abspath(root)), Path(os.path.abspath(data_dir))
    if data == target or data in target.parents or target in data.parents:
        raise ValueError("installation and data directories overlap")
    return data


def installed_data_dir(application):
    """Read the binding for an installed app without importing paths or creating anything."""
    application = Path(application)
    if _inactive_application(application):
        raise RuntimeError(f"Копия в {application} не активна. Запустите программу из папки app.")
    root = installation_root(application)
    if root == application:
        return None
    data = read_install_manifest(root)
    if data is None or data.get("layout") != INSTALL_LAYOUT:
        raise RuntimeError(f"Паспорт установки недоступен или не соответствует папке программы: {root}.")
    return Path(data["data_dir"])


def standard_data_directory():
    """Папка данных по умолчанию (без RUS_TRANSCRIBER_DATA и без паспорта установки)."""
    if os.name == "nt":
        return Path.home() / "AppData" / "Roaming" / "rus-transcriber-data"
    return Path.home() / ".local" / "share" / "rus-transcriber-data"


def application_data_directory(application):
    application = Path(application)
    program = installation_root(application)
    explicit = os.environ.get("RUS_TRANSCRIBER_DATA", "").strip()
    if explicit:
        data = Path(explicit).expanduser()
    elif program != application:
        data = installed_data_dir(application)
    else:
        data = standard_data_directory()
    resolved = data.resolve()
    if resolved == program or program in resolved.parents or (program != application and resolved in program.parents):
        raise RuntimeError(f"Папка данных {resolved} пересекается с папкой программы {program}.")
    return data.absolute()


def verify_application_start(application):
    """Stop working entry points before any import that could open the data directory."""
    application = Path(application)
    root = installation_root(application)
    if root == application:
        return
    operation = root / INSTALL_OPERATION
    if operation.exists() or is_redirected_path(operation):
        raise SystemExit(f"Операция установки не завершена: {operation}. Повторите её из проверенной поставки.")
    try:
        bound = installed_data_dir(application)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    explicit = os.environ.get("RUS_TRANSCRIBER_DATA", "").strip()
    if explicit and Path(explicit).expanduser().resolve() != bound.resolve():
        raise SystemExit(f"Папка данных из окружения ({explicit}) расходится с паспортом установки ({bound}).")


def identity(here):
    here = installation_root(here)
    git = (here / ".git").exists()
    data = None if git else read_install_manifest(here)
    installed = data is not None and data.get("layout") == INSTALL_LAYOUT
    app = here / "app" if installed else here
    out = {"release": None if is_redirected_path(app) else release(app), "commit": None, "source_state": "unknown",
           "payload_sha256": None, "manifest_status": "missing"}
    try:
        # Our own inventory, only filtered by manifest names: no supplied path is read.
        if installed:
            files = installed_file_hashes(here, data["files"])
        else:
            files = delivery_hashes(here, root=set(data["files"]) if data else None)
        out["payload_sha256"] = payload_hash(files) if files else None
    except (OSError, ValueError):
        out["manifest_status"] = "unreadable"
        return out
    # Do not accidentally inherit a parent repository when examining an installation.
    if git:
        commit = _git(here, "rev-parse", "HEAD")
        status = _git(here, "status", "--porcelain", "--untracked-files=all")
        if commit and SHA.fullmatch(commit):
            out.update(commit=commit, source_state=(
                "unknown" if status is None else "dirty" if status else "clean"),
                manifest_status="git")
        return out
    if data:
        unchanged = files == data["files"] and out["release"] == data.get("release")
        out.update(commit=data.get("commit"),
                   source_state=data["source_state"] if unchanged else "dirty",
                   manifest_status="matched" if unchanged else "modified")
    elif (here / MANIFEST).exists():
        out["manifest_status"] = "invalid"
    return out


def checked_installation_paths(source, target):
    source, target = (Path(os.path.abspath(path)) for path in (source, target))
    for directory in (source, target):
        if not directory.is_dir() or any(is_redirected_path(part) for part in (directory, *directory.parents)):
            raise ValueError("source or target is not an ordinary directory")
    if any((part / ".git").exists() or is_redirected_path(part / ".git") for part in (target, *target.parents)):
        raise ValueError("target lies in a Git working copy")
    source, target = source.resolve(), target.resolve()
    if source == target or source in target.parents or target in source.parents:
        raise ValueError("source and target directories overlap")
    return source, target


def application_file_hashes(source):
    files = {name: digest for name, digest in delivery_hashes(source).items() if name not in INSTALL_ROOT_FILES}
    if "server.py" not in files or "buildinfo.py" not in files:
        raise ValueError("source application is incomplete")
    if len({name.casefold() for name in files}) != len(files):
        raise ValueError("source contains file names that differ only by case")
    if any(checked_delivery_path(source, name) is None for name in files):
        raise ValueError("unsafe delivery path")

    return files


def _interrupted_stage(target, stage, files):
    """Files of app.new left by an interrupted preparation that may be rewritten.

    Only under an open prepare-app record (written under the installation lock before staging). Besides
    inventory names, app.new may hold only files whose path exists in app (user files the switch copies there,
    perhaps partly) and Python bytecode: they are removed, and the switch copies user files again. Anything
    else in app.new is not the installer's and stops the retry."""
    operation = target / INSTALL_OPERATION
    if not is_regular_file(operation) or not stage.is_dir() or is_redirected_path(stage):
        raise FileExistsError(stage)
    if json.loads(operation.read_text(encoding="utf-8")).get("action") != "prepare-app":
        raise FileExistsError(stage)
    names = {name.casefold() for name in files}

    def read_error(error):
        raise error

    for folder, directories, found in os.walk(stage, followlinks=False, onerror=read_error):
        parent = Path(folder)
        for name in (*directories, *found):
            if is_redirected_path(parent / name):
                raise ValueError(f"app.new contains a link: {parent / name}")
        for name in found:
            relative = (parent / name).relative_to(stage)
            if relative.as_posix().casefold() in names:
                continue
            original = target / "app" / relative
            if not (is_bytecode(relative.as_posix()) or (is_regular_file(original) and not any(
                    is_redirected_path(path) for path in original.parents if target in path.parents))):
                raise ValueError(f"app.new contains a file outside the delivery: {parent / name}")
            (parent / name).unlink()


def _bind_preparation(target, digest):
    """The delivery enters the prepare-app record before app.new appears: a retry from another one stops."""
    operation = target / INSTALL_OPERATION
    if not is_regular_file(operation):
        return
    record = json.loads(operation.read_text(encoding="utf-8"))
    if record.get("action") != "prepare-app":
        return
    if record.get("application_sha256") is None:
        record["application_sha256"] = digest
        write_operation_record(operation, record, replace=True)
    elif record["application_sha256"] != digest:
        raise DeliveryChanged("the delivery differs from the one the interrupted installation began with")


def stage_application(source, target, *, resume=False):
    """Populate an exclusive app.new from the verified delivery inventory.

    With resume (the installer passes it only when the prepare-app record predates this run), an app.new
    left by the interrupted preparation is completed in place."""
    source, target = checked_installation_paths(source, target)
    files = application_file_hashes(source)
    digest = payload_hash(files)
    _bind_preparation(target, digest)
    stage = target / APP_STAGE
    try:
        stage.mkdir()  # A foreign directory or file cannot be reused or overwritten.
    except FileExistsError:
        if not resume:
            raise
        _interrupted_stage(target, stage, files)
    for name in files:
        path = checked_delivery_path(source, name)
        dest = checked_delivery_path(stage, name)
        if path is None or dest is None or not is_regular_file(path):
            raise ValueError("delivery path changed while staging")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() or is_redirected_path(dest):
            if is_regular_file(dest) and file_hash(dest) == files[name]:
                continue
            if not is_regular_file(dest):
                raise ValueError(f"app.new contains a non-file at a delivery path: {dest}")
            dest.unlink()  # a partial copy of this delivery file by the interrupted attempt
        with dest.open("xb") as out, path.open("rb") as src:
            shutil.copyfileobj(src, out)
    if delivery_hashes(stage) != files:
        raise ValueError("staged payload differs from source")
    return digest


def check_update_payload(target, manifest, new_files):
    prior = manifest["files"]
    installed = installed_file_hashes(target, prior)
    new_names = {name.casefold() for name in new_files}
    for name in prior:
        if ((name in INSTALL_ROOT_FILES or name.casefold() in new_names)
                and installed.get(name) != prior[name]):
            raise ValueError(f"Файл установленной поставки изменён или отсутствует: {name}")
    return installed


def _preserve_application_files(current, staged, old_files, installed, new_files, *, keep_stale):
    old_names = {name.casefold(): name for name in old_files}
    new_names = {name.casefold() for name in new_files}

    def read_error(error):
        raise error

    for folder, directories, files in os.walk(current, followlinks=False, onerror=read_error):
        parent = Path(folder)
        for name in (*directories, *files):
            if is_redirected_path(parent / name):
                raise ValueError(f"В папке приложения есть ссылка: {parent / name}")
        destination = staged / parent.relative_to(current)
        for name in files:
            src = parent / name
            relative = src.relative_to(current).as_posix().casefold()
            if is_bytecode(relative):
                continue
            old_name = old_names.get(relative)
            if old_name and old_files[old_name] == installed.get(old_name):
                if relative in new_names or not keep_stale:
                    continue
            if relative in new_names:
                raise ValueError(f"Файл пользователя совпадает с файлом новой поставки: {src}")
            if not is_regular_file(src):
                raise ValueError(f"Путь к файлу пользователя недоступен: {src}")
            dest = destination / name
            destination.mkdir(parents=True, exist_ok=True)  # only under a kept file: emptied folders do not move
            with src.open("rb") as stream, dest.open("xb") as out:
                shutil.copyfileobj(stream, out)
            if file_hash(dest) != file_hash(src):
                raise ValueError(f"Файл пользователя изменился при копировании: {src}")


def write_operation_record(path, record, *, replace=False):
    if not replace:
        with path.open("x", encoding="utf-8") as journal:
            json.dump(record, journal)
            journal.flush()
            os.fsync(journal.fileno())
        return
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as journal:
        temp = Path(journal.name)
        try:
            json.dump(record, journal)
            journal.flush()
            os.fsync(journal.fileno())
        except BaseException:
            journal.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if not is_regular_file(path):
            raise ValueError("the installation journal is not a regular file")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def begin_application_switch(source, target, data_dir, *, bootstrap=False, preparation=None, keep_stale=False):
    """Switch verified app directories while leaving launch blocked for final installation checks."""
    source, target = checked_installation_paths(source, target)
    data_dir = checked_data_binding(target, data_dir)
    current, staged, previous = (target / name for name in ("app", APP_STAGE, APP_PREVIOUS))
    if is_redirected_path(staged) or not staged.is_dir() or previous.exists() or is_redirected_path(previous):
        raise ValueError("invalid or already used application staging directories")
    operation = target / INSTALL_OPERATION
    if preparation is None:
        if operation.exists() or is_redirected_path(operation):
            raise FileExistsError(operation)
    elif not is_regular_file(operation) or json.loads(operation.read_text(encoding="utf-8")) != preparation:
        raise ValueError("the preparation journal changed")
    files = application_file_hashes(source)
    if delivery_hashes(staged, include=files) != files:
        raise ValueError("staged payload differs from source")

    manifest = read_install_manifest(target)
    has_current = current.exists() or is_redirected_path(current)
    installed = {}
    if has_current:
        if manifest is None or manifest.get("layout") != INSTALL_LAYOUT:
            raise ValueError("occupied target has no supported installation manifest")
        if Path(manifest["data_dir"]) != data_dir:
            raise ValueError("data directory differs from the installation manifest")
        installed = check_update_payload(target, manifest, files)
        _preserve_application_files(current, staged, manifest["files"], installed, files, keep_stale=keep_stale)
    else:
        bootstrap_dirs = {"runtime", ".venv", "cache"} if bootstrap else set()
        for item in target.iterdir():
            if item == staged or (bootstrap and item.name == ".install.lock") or (preparation and item == operation):
                continue
            if item.name not in bootstrap_dirs or not item.is_dir() or is_redirected_path(item):
                raise ValueError("occupied target is not a clean installation")
    previous_manifest = file_hash(target / MANIFEST) if has_current else None
    record = {
        "schema": 1,
        "action": "switch-app",
        "target_dir": str(target),
        "data_dir": str(data_dir),
        "previous_manifest_sha256": previous_manifest,
        "application_sha256": payload_hash(files),
        "previous_application_files": {name: digest for name, digest in installed.items()
                                       if name not in INSTALL_ROOT_FILES},
    }
    if preparation is not None:
        if preparation["previous_manifest_sha256"] != previous_manifest:
            raise ValueError("previous manifest changed during preparation")
        if preparation.get("application_sha256") not in (None, record["application_sha256"]):
            raise DeliveryChanged("the delivery differs from the one the interrupted installation began with")
        if preparation.get("source_commit"):
            record["source_commit"] = preparation["source_commit"]
        if preparation.get("reserved_runtime"):
            record["reserved_runtime"] = preparation["reserved_runtime"]
    write_operation_record(operation, record, replace=preparation is not None)
    resume_application_switch(target, record, files)
    return record["application_sha256"]


def resume_application_switch(target, record, files):
    current, staged, previous = (target / name for name in ("app", APP_STAGE, APP_PREVIOUS))
    if any(is_redirected_path(path) for path in (current, staged, previous)):
        raise ValueError("linked application directory")
    if not staged.exists():
        if not current.is_dir() or delivery_hashes(current, include=files) != files:
            raise ValueError("published application differs from the installation record")
        return
    if not staged.is_dir() or delivery_hashes(staged, include=files) != files:
        raise ValueError("staged payload differs from the installation record")

    previous_hash = record["previous_manifest_sha256"]
    old_files = {}
    if previous_hash is not None:
        manifest = read_install_manifest(target)
        if not manifest or manifest.get("layout") != INSTALL_LAYOUT or file_hash(target / MANIFEST) != previous_hash:
            raise ValueError("previous manifest differs from the installation record")
        old_files = record["previous_application_files"]
        location = previous if previous.exists() else current
        if not location.is_dir() or delivery_hashes(location, include=old_files) != old_files:
            raise ValueError("previous application differs from its manifest")
        if location == current:
            if previous.exists() or is_redirected_path(previous):
                raise FileExistsError(previous)
            current.rename(previous)
    elif previous.exists():
        raise FileExistsError(previous)

    try:
        if current.exists() or is_redirected_path(current):
            raise FileExistsError(current)
        staged.rename(current)
    except OSError:
        if (previous_hash is not None and not current.exists() and not is_redirected_path(current)
                and previous.is_dir() and not is_redirected_path(previous)
                and file_hash(target / MANIFEST) == previous_hash
                and delivery_hashes(previous, include=old_files) == old_files):
            previous.rename(current)
        raise



def write_manifest(source, target, *, data_dir=None, environment_sha256=None):
    source, target = Path(source), Path(target)
    wanted = delivery_hashes(source)
    if data_dir is None:
        copied = delivery_hashes(target, root=set(wanted))
    else:
        data_dir = checked_data_binding(target, data_dir)
        copied = installed_file_hashes(target, wanted)
        if copied != wanted:
            raise ValueError("the new installation payload is incomplete or has changed")
    # A partial support-tree copy is allowed: the manifest describes what is actually
    # installed. Runtime and documented files are mandatory, and every included file
    # must still match the source byte for byte.
    files = {name: digest for name, digest in wanted.items() if name in copied}
    required = [name for name in root_files(source) + DOC_FILES if name in wanted]
    if (not files or any(name not in copied for name in required)
            or any(copied[name] != digest for name, digest in files.items())):
        raise ValueError("copied payload differs from source")
    # A stale file of the previous build that is still here and unchanged (kept by -KeepStaleFiles,
    # read-only, a failed copy) stays in the manifest: its origin must not be lost, the next
    # update offers it for removal again. A changed file is the user's now and is not kept.
    previous = read_install_manifest(target) if data_dir is None else None
    if previous:
        shipped = {n.casefold() for n in wanted}
        for name, digest in previous["files"].items():
            if name in files or name.casefold() in shipped or name.startswith("docs/"):
                continue
            path = checked_delivery_path(target, name)
            try:
                if path is not None and is_regular_file(path) and file_hash(path) == digest:
                    files[name] = digest
            except (OSError, ValueError):
                pass
    info = identity(source)
    data = {"schema": 1, "release": release(source), "commit": info["commit"],
            "source_state": info["source_state"], "payload_sha256": payload_hash(files),
            "files": files}
    if data_dir is not None:
        data.update(layout=INSTALL_LAYOUT, data_dir=str(data_dir), target_dir=os.path.abspath(target))
        if environment_sha256 is not None:
            data["environment_inventory_sha256"] = environment_sha256
    tmp = target / (MANIFEST + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target / MANIFEST)
    finally:
        tmp.unlink(missing_ok=True)
    return data


def list_root(source, target=None):
    """Names for install.ps1 step 4; refuses links in the source or under the same name
    in the target, where Copy-Item would write through them."""
    names = root_files(source)
    places = [Path(source)] + ([Path(target)] if target else [])
    if any(_link(place / name) for place in places for name in names):
        raise ValueError("linked delivery entry")
    return names


REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: junctions and other Windows links
NAME_LIMIT = 260


def is_redirected_path(path):
    """Link of any kind, including a junction on a Python without Path.is_junction."""
    if _link(path):
        return True
    try:
        return bool(path.lstat().st_file_attributes & REPARSE_POINT)
    except AttributeError:  # not Windows: st_file_attributes does not exist
        return False
    except OSError:
        return False


def _program_name(name):
    """The same rule root_files applies: a top-level program file, never data or a transcript."""
    return bool(ROOT_NAME.fullmatch(name)) and ".transcript." not in name.lower() and (
        name.lower().endswith(PROGRAM_SUFFIXES) or name in FIXED_ROOT_FILES)


def checked_delivery_path(target, name):
    """Path of a delivery name under target, or None if it is not a plain delivery name.

    A manifest is installed data, not trusted input: only a root program file, one file
    directly under docs/ (.md), or a file under tools/, tests/ or examples/ is accepted, with
    no absolute path, drive, backslash, '.', '..' or empty part. An existing part of the
    path (a folder or the file itself) that is a link is refused, so nothing outside the
    program folder can be reached through it.
    """
    if not isinstance(name, str) or not name or len(name) > NAME_LIMIT:
        return None
    if "\\" in name or ":" in name or "\0" in name or name.startswith("/"):
        return None
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if len(parts) == 1:
        if not _program_name(name):
            return None
    elif parts[0] == "docs":
        if len(parts) != 2 or not ROOT_NAME.fullmatch(parts[1]) or not parts[1].endswith(".md"):
            return None
    elif parts[0] not in SUPPORT_DIRS:
        return None
    here = Path(target)
    for part in parts:
        here = here / part
        if is_redirected_path(here):
            return None
    return here


def is_regular_file(path):
    return path.is_file() and not is_redirected_path(path)


def _links_under(target):
    """Links inside the folders an update writes to (a link at the top counts as one)."""
    target = Path(target)
    found = []
    for sub in SUPPORT_DIRS + ("docs",):
        base = target / sub
        if is_redirected_path(base):
            found.append(sub)
            continue
        if not base.is_dir():
            continue
        for root, dirs, files in os.walk(base, followlinks=False):
            parent = Path(root)
            keep = []
            for d in sorted(dirs):
                if is_redirected_path(parent / d):
                    found.append((parent / d).relative_to(target).as_posix())
                else:
                    keep.append(d)
            dirs[:] = keep
            found.extend((parent / n).relative_to(target).as_posix()
                         for n in sorted(files) if is_redirected_path(parent / n))
    return sorted(found)


def stale_report(source, target):
    """What an update could remove from target, without changing anything.

    stale        files listed in the previous build-info.json, absent from the new source
                 and byte-identical to what was installed: provably ours, deletable;
    modified     the same, but changed (or not a plain file) since installation: kept;
    unknown      files under tools/, tests/, examples/ that the source does not ship and
                 the previous manifest never listed: possibly the user's own;
    root_unknown program files at the top level of target that the source does not ship
                 and the previous manifest never listed (shown only, never removed).
    links        links (symlink, junction) under tools/, tests/, examples/, docs/: an update
                 would write through them, so install.ps1 refuses to start.
    Without a valid previous manifest nothing is stale: files are only shown.
    Names are compared without regard to case (Windows keeps the old spelling of a file
    that a new version spells differently, so Foo.py -> foo.py must not look removed).
    """
    source, target = Path(source), Path(target)
    new = delivery_hashes(source)
    old = read_install_manifest(target)
    old_files = old["files"] if old else {}
    report = {"manifest": old is not None, "stale": [], "modified": [], "unknown": [],
              "root_unknown": [], "links": _links_under(target)}
    new_keys = {n.casefold() for n in new}
    for name in sorted(set(old_files) - set(new)):
        if name.casefold() in new_keys:
            continue  # the same file under another spelling of its name: still shipped
        top = name.split("/")[0]
        if top in SUPPORT_DIRS and not (source / top).is_dir():
            continue  # the source ships no such folder at all: leave the installed one alone
        path = checked_delivery_path(target, name)
        if path is None or not (path.exists() or path.is_symlink()):
            continue
        try:
            same = is_regular_file(path) and file_hash(path) == old_files[name]
        except (OSError, ValueError):
            same = False
        report["stale" if same else "modified"].append(name)
    seen = new_keys | {n.casefold() for n in old_files}
    for sub in SUPPORT_DIRS:
        base = target / sub
        if not base.is_dir() or is_redirected_path(base):
            continue
        for root, dirs, files in os.walk(base, followlinks=False):
            parent = Path(root)
            dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not is_redirected_path(parent / d))
            for n in sorted(files):
                if n.endswith((".pyc", ".pyo")):
                    continue
                rel = (parent / n).relative_to(target).as_posix()
                # tools/tools/..., tests/tests/...: copies by an old installer, removed by it
                if rel.casefold() in seen or rel.startswith(f"{sub}/{sub}/"):
                    continue
                if checked_delivery_path(target, rel) is not None and is_regular_file(parent / n):
                    report["unknown"].append(rel)
    report["unknown"].sort()
    if target.is_dir():
        wanted = {n for n in new_keys if "/" not in n}
        known = {n.casefold() for n in old_files}
        report["root_unknown"] = [n for n in root_files(target)
                                  if n.casefold() not in wanted and n.casefold() not in known
                                  and is_regular_file(target / n)]
    return report


def prune(source, target, what, shown):
    """Delete the files of stale_report under `what` ("stale" or "unknown") that were shown.

    `shown` is the report install.ps1 printed to the person before it copied anything:
    only names in both that report and the current one are deleted. A name that appeared
    since (the copy itself, a dot-file) is `skipped`, a shown name that is no longer a
    candidate is `gone`; neither is touched. Each name is checked again right before
    deletion; only plain files are removed, never folders (empty folders left under
    tools/, tests/, examples/ and docs/ are removed), never anything outside target.
    Returns (removed, failed, skipped, gone).
    """
    report = stale_report(source, target)
    shown_names = {n for n in shown.get(what, []) if isinstance(n, str)}
    current = set(report[what])
    removed, failed = [], []
    skipped = sorted(current - shown_names)
    gone = sorted(shown_names - current)
    for name in report[what]:
        if name not in shown_names:
            continue
        path = checked_delivery_path(target, name)
        if path is None or not is_regular_file(path):
            failed.append(name)
            continue
        try:
            path.unlink()
            removed.append(name)
        except OSError:
            failed.append(name)
            continue
        folder = path.parent
        while folder != Path(target) and folder.parent != Path(target) and not is_redirected_path(folder):
            try:
                folder.rmdir()  # only an empty folder goes; a non-empty one raises
            except OSError:
                break
            folder = folder.parent
    return removed, failed, skipped, gone


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", required=True)
    p.add_argument("--target")
    p.add_argument("--data-dir", help="write the manifest for an app layout with this data directory")
    p.add_argument("--begin-app-switch", action="store_true",
                   help="switch a verified app.new while leaving launch blocked")
    p.add_argument("--stage-app", action="store_true",
                   help="build and verify a new app.new under --target")
    p.add_argument("--resume", action="store_true",
                   help="with --stage-app: complete an app.new left by an interrupted preparation")
    p.add_argument("--list-root", action="store_true",
                   help="print top-level program files of --source, one per line")
    p.add_argument("--stale-report", action="store_true",
                   help="print JSON: files an update could remove from --target (changes nothing)")
    p.add_argument("--prune", choices=("stale", "unknown"),
                   help="delete the files under this heading of the report; print JSON")
    p.add_argument("--shown-stdin", action="store_true",
                   help="with --prune: the --stale-report JSON shown to the person, read from stdin; "
                        "only names present in it are deleted")
    p.add_argument("--shown-file",
                   help="the same, from a file (install.ps1 uses this: a console with code page 65001 "
                        "puts a BOM at the start of piped input)")
    a = p.parse_args()
    if a.begin_app_switch:
        if not a.target or not a.data_dir or a.stage_app or a.list_root or a.stale_report or a.prune:
            p.error("--begin-app-switch requires --target and --data-dir without other operations")
        try:
            print(begin_application_switch(a.source, a.target, a.data_dir))
        except (OSError, ValueError):
            p.exit(1, "Build identity: could not switch app.new.\n")
        return
    if a.stage_app:
        if not a.target or a.data_dir or a.list_root or a.stale_report or a.prune:
            p.error("--stage-app requires --target without other operations")
        try:
            print(stage_application(a.source, a.target, resume=a.resume))
        except DeliveryChanged:
            p.exit(EXIT_DELIVERY_CHANGED, "Build identity: the delivery changed since the interrupted preparation.\n")
        except (OSError, ValueError):
            p.exit(1, "Build identity: could not prepare app.new.\n")
        return
    if a.data_dir and (not a.target or a.stale_report or a.prune or a.list_root):
        p.error("--data-dir requires writing a manifest to --target")
    if a.stale_report or a.prune:
        if not a.target:
            p.exit(2, "Build identity: --target is required.\n")
        try:
            if a.prune:
                if not (a.shown_stdin or a.shown_file):
                    p.exit(2, "Build identity: --prune requires --shown-stdin or --shown-file.\n")
                if a.shown_file:
                    raw = Path(a.shown_file).read_bytes()
                else:
                    raw = sys.stdin.buffer.read()
                # a leading BOM (Windows PowerShell with code page 65001) is not part of the JSON
                shown = json.loads(raw.decode("utf-8-sig"))
                if not isinstance(shown, dict):
                    raise ValueError("shown list")
                removed, failed, skipped, gone = prune(a.source, a.target, a.prune, shown)
                out = {"removed": removed, "failed": failed, "skipped": skipped, "gone": gone}
            else:
                out = stale_report(a.source, a.target)
        except (OSError, ValueError):
            p.exit(1, "Build identity: stale files could not be listed.\n")
        print(json.dumps(out))  # ASCII only: install.ps1 reads it whatever the console code page
        return
    if a.list_root:
        try:
            names = list_root(a.source, a.target)
        except (OSError, ValueError):
            p.exit(1, "Build identity: program files could not be listed.\n")
        if not names:
            p.exit(1, "Build identity: no program files found.\n")
        print("\n".join(names))
        return
    try:
        out = write_manifest(a.source, a.target, data_dir=a.data_dir) if a.target else identity(a.source)
    except (OSError, ValueError):
        p.exit(1, "Build identity: payload could not be verified.\n")
    print(json.dumps({k: v for k, v in out.items() if k not in ("files", "data_dir", "target_dir")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
