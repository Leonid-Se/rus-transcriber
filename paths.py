"""Все тяжёлые и временные данные — внутри папки программы, чтобы удалялось одной папкой.

    <папка программы>\\cache\\huggingface   модели pyannote и onnx-asr   (HF_HOME)
    <папка программы>\\cache\\torch         кэш PyTorch                   (TORCH_HOME)
    <папка программы>\\cache\\gigaam        модели GigaAM для PyTorch
    <папка программы>\\cache\\openvino      скомпилированные под Arc/NPU модели
    <папка программы>\\cache\\pip           кэш pip процессов программы    (PIP_CACHE_DIR; установщик — %LOCALAPPDATA%\\pip\\Cache)

Данные пользователя лежат отдельно от программы, в DATA_DIR (не вложена в папку программы):
    RUS_TRANSCRIBER_DATA, иначе <домашняя папка>\\AppData\\Roaming\\rus-transcriber-data
    Путь строится от домашней папки, а не от переменных %APPDATA% / %LOCALAPPDATA%: в Claude Desktop из Microsoft
    Store они подменяются скрытой папкой внутри пакета Claude (Packages\\Claude_*\\LocalCache\\...). Проверка:
    папка должна быть видна в Проводнике по адресу %APPDATA%\\rus-transcriber-data; если нет, задайте RUS_TRANSCRIBER_DATA.
    DATA_DIR\\config.json                 только отличия от умолчаний (settings.py)
    DATA_DIR\\groups\\<группа>\\vocab.json, voices.json   словарь и голосовой профиль группы — один переносимый каталог
    DATA_DIR\\jobs                        статусы и логи задач
    DATA_DIR\\bench                       тексты и отчёт теста скорости
В папку программы кроме cache и .venv ничего не пишется. Все пути выбираются здесь.

Если переменная окружения уже задана (например, HF_HOME на другом диске), она не меняется.
Импортировать до torch / pyannote / huggingface_hub.
"""
import os
from pathlib import Path

import buildinfo

HERE = Path(__file__).resolve().parent
PROGRAM_DIR = buildinfo.installation_root(HERE)
CACHE = PROGRAM_DIR / "cache"
DATA_SCHEMA = 1


# Задана ли папка данных явно — запоминается ОДИН раз при загрузке модуля. Позже переменную могут снять или
# подменить (тесты, дочерний процесс), но решение «это не стандартное место» уже принято (случай 09.11.2026:
# прежний перенос старой раскладки принял настоящую папку данных за «прежнее место» и перенёс её).
EXPLICIT = bool(os.environ.get("RUS_TRANSCRIBER_DATA", "").strip())
DATA_DIR = buildinfo.application_data_directory(HERE).resolve()
GROUPS = DATA_DIR / "groups"
JOBS = DATA_DIR / "jobs"
BENCH = DATA_DIR / "bench"
CONFIG_FILE = DATA_DIR / "config.json"
STATE_DB = DATA_DIR / "state.sqlite3"  # создаётся только явной операцией: initialize_recording_store,
                                       # или шаг «База записей» install.ps1 (новая установка)
HYPOTHESES = DATA_DIR / "hypotheses"   # гипотезы моделей (hypstore); создаётся только при первой записи
for _d in (GROUPS, JOBS, BENCH):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def safe_group(group):
    value = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (group or "default"))
    if len(value) > 64:
        raise ValueError("имя группы длиннее 64 символов")
    reserved = {"CON", "PRN", "AUX", "NUL",
                *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if value.split(".", 1)[0].upper() in reserved:
        raise ValueError("имя группы зарезервировано Windows")
    return value


def group_dir(group):
    return GROUPS / safe_group(group)


def voices_path(group):
    return group_dir(group) / "voices.json"


def vocab_path(group):
    return group_dir(group) / "vocab.json"


def list_groups():
    """Группы, у которых есть словарь или голосовой профиль."""
    try:
        return sorted(d.name for d in GROUPS.iterdir()
                      if d.is_dir() and ((d / "vocab.json").exists() or (d / "voices.json").exists()))
    except OSError:
        return []


def pick_group(explicit=None, default=None):
    """Группа без словаря рядом с записью: явная → default_group из config.json → единственная в DATA_DIR.
    Нет групп — None (расшифровка без словаря). Несколько и ничего не выбрано — понятная ошибка."""
    for g in (explicit, default):
        if g:
            return safe_group(g)
    gs = list_groups()
    if len(gs) > 1:
        raise RuntimeError("В данных несколько групп (" + ", ".join(gs) + "): укажите group в start_transcription, "
                           "положите rus-transcriber.vocab.json рядом с записью или задайте default_group в config.json")
    return gs[0] if gs else None
GIGAAM_DIR = CACHE / "gigaam"
OPENVINO_DIR = CACHE / "openvino"

for _var, _sub in (("HF_HOME", "huggingface"), ("TORCH_HOME", "torch"), ("PIP_CACHE_DIR", "pip")):
    os.environ.setdefault(_var, str(CACHE / _sub))
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# Проверка HTTPS-сертификатов средствами Windows, а не только bundle OpenSSL Python.
# Windows достраивает цепочку и учитывает системные корни, которых может не быть в certifi.
# Это не обходит ошибки самого сервера: просроченный листовой сертификат будет отклонён
# и здесь (например, при скачивании моделей GigaAM; см. docs/model-download-certificate.md).
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass
