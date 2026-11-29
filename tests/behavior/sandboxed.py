"""Отдельный процесс песочницы для сценариев голосов (`voicekit`): папка данных, временная папка и рабочий каталог
задаются окружением нового процесса до первого импорта программы (T296-5…7).

Так все пути программы — `paths.*` и их копии в других модулях (`core.JOBS`, `confirm.LOG`…), каталоги, которые
модули создают при импорте, кэши и временные файлы — с самого начала лежат в песочнице, независимо от того, что
и в каком порядке уже загружено в процессе тестов. Подмена путей в загруженных модулях не нужна.

Этот модуль программу не импортирует: его загружает и процесс тестов, и процесс песочницы.
- `in_sandbox` — декоратор метода `unittest`: в процессе тестов метод запускает себя же в новом процессе
  песочницы и падает с его выводом; в процессе песочницы выполняется тело. Пропуск в процессе песочницы — тоже
  падение, с причиной (T296-9).
- `run_test(case, name)` — так же выполнить в песочнице метод `name` того же класса (в том числе не `test_*`).
- `call(file, func)` — функция `func()` модуля `file` в процессе песочницы; её строку (текст эталона) возвращает
  процессу тестов. Для эталонов S02, S08, S10, S14.
- `spawn(code)` — код в новом процессе песочницы. После успешного процесса (код 0) песочница удаляется, ошибка
  уборки не глушится; после сбоя или таймаута остаётся для разбора, её путь — в выводе и в сообщении (T296-8).
- `inside()`, `root()` — признак процесса песочницы и её папка (`root()/data`, `root()/temp`)."""
import functools
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ENV = "RT_BEHAVIOR_SANDBOX"
HERE = Path(__file__).resolve().parent          # tests/behavior
TESTS = HERE.parent
PROJECT = TESTS.parent
TIMEOUT = 300


def inside():
    """Это процесс песочницы (переменную ставит `spawn`)."""
    return bool(os.environ.get(ENV))


def root():
    """Папка песочницы этого процесса: `data` — папка данных, `temp` — TEMP/TMP, сама папка — рабочий каталог."""
    if not inside():
        raise AssertionError(f"не процесс песочницы: нет {ENV} (tests/behavior/sandboxed.py)")
    return Path(os.environ[ENV])


def environment(box, mark=True):
    """Окружение процесса песочницы `box`: папка данных, TEMP/TMP, без .pyc, UTF-8; `mark` — признак песочницы."""
    env = {k: v for k, v in os.environ.items() if k != ENV}
    env.update({"RUS_TRANSCRIBER_DATA": str(box / "data"), "TEMP": str(box / "temp"), "TMP": str(box / "temp"),
                "TMPDIR": str(box / "temp"), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8"})
    if mark:
        env[ENV] = str(box)
    return env


def spawn(code, mark=True, timeout=TIMEOUT):
    """Выполнить `code` в новом процессе с окружением новой песочницы (рабочий каталог — песочница, в `sys.path` —
    tests/behavior, tests и корень проекта). -> (код выхода, вывод, текст `result.txt` песочницы или None).
    Код 0 — песочница удаляется (ошибка уборки не глушится). Иначе она остаётся до разбора, и к выводу дописан её
    путь; таймаут — AssertionError с путём (T296-8)."""
    box = Path(tempfile.mkdtemp(prefix="rt-voicekit-"))
    for sub in ("data", "temp"):
        (box / sub).mkdir()
    boot = f"import sys\nsys.path[:0] = {[str(HERE), str(TESTS), str(PROJECT)]!r}\n"
    try:
        out = subprocess.run([sys.executable, "-B", "-c", boot + code], cwd=box, env=environment(box, mark),
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as ex:
        raise AssertionError(f"процесс песочницы не закончился за {timeout} с; {KEPT}{box}") from ex
    result = box / "result.txt"
    text = result.read_text(encoding="utf-8") if result.exists() else None
    output = out.stdout + out.stderr
    if out.returncode == 0:
        shutil.rmtree(box)
    else:
        output += f"\n{KEPT}{box}\n"
    return out.returncode, output, text


KEPT = "песочница оставлена для разбора: "


def run_test(case, name):
    """Метод `name` класса теста `case` — в новом процессе песочницы. Сбой, ошибка и пропуск там — падение `case`
    с выводом процесса (T296-9): пропущенный внутри тест снаружи зелёным не выглядит."""
    module = sys.modules[type(case).__module__]
    file = Path(module.__file__).resolve()
    target = f"{file.stem}.{type(case).__qualname__}.{name}"
    code = (f"sys.path.insert(0, {str(file.parent)!r})\n"
            "import unittest\n"
            f"suite = unittest.defaultTestLoader.loadTestsFromName({target!r})\n"
            "result = unittest.TextTestRunner(stream=sys.stdout, verbosity=0).run(suite)\n"
            "for test, reason in result.skipped:\n"
            "    print(f'пропуск в процессе песочницы: {test.id()}: {reason}')\n"
            "ok = result.wasSuccessful() and result.testsRun == 1 and not result.skipped\n"
            "sys.exit(0 if ok else 1)\n")
    code_, output, _ = spawn(code)
    if code_ != 0:
        case.fail(f"в процессе песочницы ({target}):\n{output[-6000:]}")


def in_sandbox(test):
    """Декоратор метода теста: тело выполняется только в процессе песочницы (`run_test`)."""
    @functools.wraps(test)
    def wrapper(self):
        if inside():
            return test(self)
        return run_test(self, test.__name__)
    return wrapper


def call(file, func):
    """`func()` модуля `file` в процессе песочницы -> её строка. Для эталона: функция строит текст сама, пути
    песочницы заменяет метками (`Golden.roots.append(sandboxed.root())`)."""
    file = Path(file).resolve()
    code = (f"sys.path.insert(0, {str(file.parent)!r})\n"
            "import importlib\n"
            f"text = getattr(importlib.import_module({file.stem!r}), {func!r})()\n"
            "import sandboxed\n"
            "(sandboxed.root() / 'result.txt').write_text(text, encoding='utf-8')\n")
    code_, output, text = spawn(code)
    if code_ != 0 or text is None:
        raise AssertionError(f"{file.name}:{func} в процессе песочницы — код {code_}:\n{output[-6000:]}")
    return text
