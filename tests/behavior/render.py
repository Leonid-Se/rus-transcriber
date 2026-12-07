"""Построить эталоны поведения текущим кодом и сравнить с файлами `tests/behavior/golden/` (или перезаписать).

    python -B tests/behavior/render.py                 # все сценарии: дифф с эталонами, код 1 при расхождении
    python -B tests/behavior/render.py S04 S05         # только названные
    python -B tests/behavior/render.py --write S05     # перезаписать эталон S05 (только явно и по ID)
    python -B tests/behavior/render.py --print S01     # напечатать построенный текст

Перезапись — изменение поведения: в описании PR нужен раздел «Изменение поведения» с ID и фразой «почему так
правильно» (шаг CI «Behavior changes», план правил кодом, Б.5–Б.6). `--write` без ID не принимается.

Папка данных, TEMP и TMP — новая временная папка на запуск (удаляется в конце): программа не видит настоящих
данных и не пишет в них. Задаётся до импорта программы."""
import argparse
import atexit
import difflib
import os
import shutil
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    _SANDBOX = tempfile.mkdtemp(prefix="rt-behavior-")
    atexit.register(shutil.rmtree, _SANDBOX, ignore_errors=True)
    for _name, _sub in (("RUS_TRANSCRIBER_DATA", "data"), ("TEMP", "temp"), ("TMP", "temp"), ("TMPDIR", "temp")):
        os.makedirs(os.path.join(_SANDBOX, _sub), exist_ok=True)
        os.environ[_name] = os.path.join(_SANDBOX, _sub)
    tempfile.tempdir = None                         # TEMP сменился: tempfile берёт папку заново
    os.environ.setdefault("PYTHONUTF8", "1")

sys.path.insert(0, str(Path(__file__).resolve().parent))


def golden_path(sid):
    import kit
    return kit.GOLDEN / f"{sid}.txt"


def read_golden(sid):
    path = golden_path(sid)
    return path.read_bytes().decode("utf-8") if path.is_file() else None


def write_golden(sid, text):
    path = golden_path(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))          # UTF-8 без BOM, переносы LF


def diff(sid, expected, got):
    return "".join(difflib.unified_diff((expected or "").splitlines(True), got.splitlines(True),
                                        f"golden/{sid}.txt", f"построено/{sid}.txt"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("ids", nargs="*", help="ID сценариев (по умолчанию все)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="перезаписать эталоны названных ID")
    mode.add_argument("--print", action="store_true", help="напечатать построенный текст")
    a = ap.parse_args(argv)
    import scenarios
    unknown = [i for i in a.ids if i not in scenarios.SCENARIOS]
    if unknown:
        ap.error(f"нет сценариев: {', '.join(unknown)}; есть: {', '.join(scenarios.SCENARIOS)}")
    if a.write and not a.ids:
        ap.error("--write — только с ID: перезапись всех эталонов разом не принимается")
    code = 0
    for sid in a.ids or list(scenarios.SCENARIOS):
        got = scenarios.render(sid)
        if a.print:
            sys.stdout.write(got)
            continue
        expected = read_golden(sid)
        if a.write:
            write_golden(sid, got)
            print(f"{sid}: {'без изменений' if got == expected else 'записан'}")
        elif got != expected:
            code = 1
            print(f"{sid}: не совпадает с эталоном" if expected is not None else f"{sid}: эталона нет")
            sys.stdout.write(diff(sid, expected, got))
        else:
            print(f"{sid}: совпадает")
    return code


if __name__ == "__main__":
    sys.exit(main())
