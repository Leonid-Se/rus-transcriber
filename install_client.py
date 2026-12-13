"""Manage just the rus-transcriber connection of a single Claude Desktop configuration."""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import buildinfo

SERVER = "rus-transcriber"
TOKEN_PLACEHOLDER = "ВСТАВЬТЕ_СЮДА_hf_ТОКЕН"


class OtherInstallation(ValueError):
    """The selected record needs explicit permission to change its target."""


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повторяющийся ключ в настройках Claude.")
        result[key] = value
    return result


def _read(raw, *, exact=False):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_pairs,
                      parse_float=Decimal if exact else float)


def _assert_plain(path):
    if any(buildinfo.is_redirected_path(p) for p in (path, *path.parents)):
        raise ValueError("Путь к файлу настроек или резерву проходит через ссылку.")


def _command(target):
    return str(buildinfo.venv_python(target)), [str(target / "app" / "server.py")]


def _backup_entry(entry, data, config_path):
    command, args, env = entry.get("command"), entry.get("args"), entry.get("env")
    if not (isinstance(command, str) and Path(command).is_absolute()
            and Path(command).name.casefold() in ({"python.exe"} if os.name == "nt" else {"python", "python3"})
            and isinstance(args, list) and len(args) == 1 and isinstance(args[0], str)
            and Path(args[0]).is_absolute() and Path(args[0]).name.casefold() == "server.py"):
        raise ValueError("Формат прежней записи rus-transcriber не позволяет создать резерв без секретов.")
    backup = {"command": command, "args": args}
    saved_data = env.get("RUS_TRANSCRIBER_DATA") if isinstance(env, dict) else None
    if isinstance(saved_data, str) and Path(saved_data).is_absolute():
        backup["env"] = {"RUS_TRANSCRIBER_DATA": saved_data}
    folder = data / "backups" / "install"
    _assert_plain(folder)
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"rus-transcriber-{uuid4().hex}.json"
    with file.open("x", encoding="utf-8") as out:
        json.dump({"config": str(config_path), "created_at": datetime.now(timezone.utc).isoformat(),
                   SERVER: backup}, out, ensure_ascii=False, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())


def change_connection(path, target, data, *, remove=False, token=None, replace_other=False):
    path, target, data = Path(path).absolute(), Path(target).absolute(), Path(data).absolute()
    _assert_plain(path)
    original = path.read_bytes() if path.exists() else None
    config = _read(original) if original is not None else {}
    if not isinstance(config, dict):
        raise ValueError("Настройки Claude должны быть объектом JSON.")
    servers = config.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcpServers в настройках Claude должен быть объектом JSON.")
    old = servers.get(SERVER)
    if SERVER in servers and not isinstance(old, dict):
        raise ValueError("Некорректная запись подключения rus-transcriber.")
    command, args = _command(target)
    same = bool(old and isinstance(old.get("command"), str) and isinstance(old.get("args"), list)
                and len(old["args"]) == 1 and isinstance(old["args"][0], str)
                and Path(old["command"]) == Path(command) and Path(old["args"][0]) == Path(args[0]))
    if remove:
        if not same:
            return False
        servers.pop(SERVER)
    else:
        if old is not None and not same and not replace_other:
            raise OtherInstallation("Выбранная запись Claude указывает на другую установку.")
        new = dict(old or {}) if same else {}
        env = new.get("env", {})
        if not isinstance(env, dict):
            raise ValueError("Некорректный объект env подключения rus-transcriber.")
        env = dict(env)
        env.update(RUS_TRANSCRIBER_DATA=str(data))
        if token:
            env["HF_TOKEN"] = token
        elif os.name == "nt":
            env.setdefault("HF_TOKEN", TOKEN_PLACEHOLDER)
        new.update(command=command, args=args, env=env)
        if new == old:
            return False
        servers[SERVER] = new
    config["mcpServers"] = servers
    encoded = (json.dumps(config, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    checked = _read(encoded, exact=True)
    if original is not None:
        before = _read(original, exact=True)
        for obj in (before, checked):
            obj.get("mcpServers", {}).pop(SERVER, None)
        before.setdefault("mcpServers", {})
        if before != checked:
            raise ValueError("Проверка обнаружила изменение других настроек Claude.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        _assert_plain(path)
        if (path.read_bytes() if path.exists() else None) != original:
            raise ValueError("Настройки Claude изменились во время проверки.")
        if old is not None:
            _backup_entry(old, data, path)
        if original is None:
            os.link(temp, path)
        else:
            if path.read_bytes() != original:
                raise ValueError("Настройки Claude изменились во время подготовки резерва.")
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--replace-other", action="store_true")
    args = parser.parse_args()
    try:
        changed = change_connection(args.config, args.target, args.data_dir, remove=args.remove,
                                    token=os.environ.get("RUS_TRANSCRIBER_INSTALL_TOKEN"), replace_other=args.replace_other)
    except OtherInstallation as exc:
        parser.exit(3, str(exc) + "\n")
    except (OSError, ValueError):
        parser.exit(1, "Не удалось безопасно изменить запись подключения Claude.\n")
    print("changed" if changed else "unchanged")
