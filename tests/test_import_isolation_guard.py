"""Страж изоляции импорта (Ш-0в): модуль тестов, загружающий программу, обязан задать временную папку данных
ДО этого импорта.

Случай 25.11.2026: `tests/test_always_layer.py` импортировал `hypotheses`, `paths` и т. д. до того, как задал
`RUS_TRANSCRIBER_DATA`. PR прошёл: запускатель `tests/run_parallel.py` сам задаёт переменную каждой группе.
Красным стал только последовательный прогон `main` (`unittest discover` одним процессом), где
`test_data_safety.test_tests_run_in_temp_data_dir` увидел папку данных не во временной папке: `main` был красным
52 минуты (исправлено 410d16c). Этот страж ловит такое на PR, чтением исходников.

Правило «модуль импортирует программу». Программа — модули корня репозитория, а также `lab/` и `tools/`, которые
сами (по цепочке импортов, выполняемых при загрузке) тянут `paths`: от этого модуля зависит папка данных.
Тестовый модуль «загружает программу», если

  * при его загрузке (верхний уровень, включая `if`/`try`/`with`, тела классов и вызываемые на верхнем уровне
    функции этого же файла) выполняется `import`/`from … import` такого модуля, в любой записи: `import core`,
    `import tests.db_record`, `from tests import db_record`, `from . import db_record`, `from lab import x`,
    а также `importlib.import_module("модуль")` и `__import__("модуль")`; либо
  * то же внутри функции (и лямбды), которая на верхнем уровне не вызывается, либо `mock.patch("модуль.имя")` /
    `patch("модуль.имя")` — это загрузка «лениво», при запуске теста: изоляция нужна и тут, потому что модуль
    можно запустить одним, без других тестов; либо
  * он импортирует другой модуль каталога `tests/`, который сам загружает программу, не задав папку данных
    (например, `db_record`).

Модуль «задаёт папку данных» только записью переменной, выполняемой на верхнем уровне: присваивание
`os.environ["RUS_TRANSCRIBER_DATA"] = …`, `os.environ.setdefault(…)`, `os.environ.update(…)`, `os.putenv(…)`; либо
импорт тестового модуля, который так делает («общий помощник», в том числе по цепочке помощников). Чтение
(`os.environ.get`), строка в тексте, документации или условии записью не считаются. `with mock.patch.dict(os.environ,
{…})` защищает только импорты внутри `with`: после выхода переменная восстановлена. Порядок — по выполнению: события
верхнего уровня сортируются по месту в файле, вызов функции этого же файла разворачивается в месте вызова,
запись внутри `if` считается по своей строке, а не по строке `if`; блок `if __name__ == "__main__":` при загрузке не
выполняется. Цикл импортов между тестовыми модулями — не
действие (как в Python: частично загруженный модуль повторно не выполняется).

Нарушение: загрузка до записи переменной (по порядку выполнения), либо ленивая загрузка в модуле, который запись
на верхнем уровне не выполняет вовсе. Модули без загрузки программы (читают исходники, запускают процессы, работают
только с `tempfile`) страж не касается. Служебные модули `tests/` без префикса `test_` (`db_record`,
`migrated_record`…) отдельно не проверяются, потому что сами не запускаются: их проверяют те, кто их импортирует.

Что страж НЕ ловит (ограничения): вычисляемые и неконстантные имена модулей и ключа переменной; `getattr`;
`patch.dict` не в `with` (декоратор, `.start()`) — запись не засчитывается; программу, которую подмодуль
подгружает лениво внутри своей функции; вызовы методов и функций из других файлов на верхнем уровне; импорт
в других каталогах; запись, спрятанную в цикл или условие, которое не выполнится (запись под `if` считается
выполненной); и то, что задан именно временный путь (это проверяет `test_data_safety`).

Список ALLOWED — храповик и долг на 29.11.2026: модули, которые не следуют правилу, но проходят на `main`, потому
что полагаются на порядок загрузки (раньше по алфавиту папку данных задаёт цепочка test_agent_conspect_quote_marks →
test_overlap_unmeasured) или на запускатель `run_parallel.py`. Список заморожен: новый модуль с нарушением роняет
тест (в этом цель стража); запись, с которой нарушения уже нет, тоже роняет тест («уберите из ALLOWED») — список
только сокращается. Чинить записи надо отдельными PR, пачками, в тихое окно (правка начала файла задевает файлы,
которые правят параллельные PR), через один общий помощник в tests/, а не копированием блока в каждый модуль.
Только чтение исходников (ast, без импорта paths, core, server)."""
import ast
import functools
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
SELF = Path(__file__).resolve()
ENV_NAME = "RUS_TRANSCRIBER_DATA"
PROGRAM_DIRS = (ROOT, ROOT / "lab", ROOT / "tools")
PACKAGES = {"tests", "lab", "tools"}      # каталоги, импортируемые как пакеты: `from tests import db_record`

R_TOP = ("импорт программы на верхнем уровне без своего блока: в прогоне одним процессом папку данных "
         "задаёт модуль, загруженный раньше (test_agent_conspect_quote_marks → test_overlap_unmeasured), в PR — "
         "запускатель; один (python -m unittest tests.<модуль>) модуль не изолирован")
R_HELPER = ("импортирует служебный модуль db_record (он грузит paths) без своего блока; те же условия, что у R_TOP")
R_LAZY = ("программа грузится внутри теста, на верхнем уровне папка данных не задана; безопасно, пока модуль "
          "идёт после тех, что задали её, или под запускателем")

# Долг на 29.11.2026 (решение Архитектора №3: сейчас не чинить). Только сокращается; чинить пачками отдельными
# PR через общий помощник, не копией блока.
ALLOWED = {
    "test_backup_damaged": R_TOP,
    "test_check_before_write": R_TOP,
    "test_cloud_consent": R_TOP,
    "test_conflict_diagnostics": R_TOP,
    "test_conflict_replace": R_TOP,
    "test_conflict_write_guard": R_TOP,
    "test_conspect_content_staleness": R_TOP,
    "test_core_split": R_TOP,
    "test_hotspots": R_TOP,
    "test_hypotheses_save": R_TOP,
    "test_l4a_new_records_db_only": R_TOP,
    "test_leftovers": R_TOP,
    "test_legacy_speaker_review": R_TOP,
    "test_long_parts": R_TOP,
    "test_new_install_store": R_TOP,
    "test_p3_workflow": R_TOP,
    "test_p5_screen": R_TOP,
    "test_p6_acceptance": R_TOP,
    "test_precise_doubts": R_TOP,
    "test_quote_repair": R_TOP,
    "test_quote_slots": R_TOP,
    "test_quotes_one_by_one": R_TOP,
    "test_recordings": R_TOP,
    "test_review_page_port": R_TOP,
    "test_run_words_golden": R_TOP,
    "test_screen_port": R_TOP,
    "test_screen_quote_marks": R_TOP,
    "test_screen_small_fixes": R_TOP,
    "test_sections_contract": R_TOP,
    "test_speaker_hints": R_TOP,
    "test_stage5_status": R_TOP,
    "test_stage5_whisper_fallback": R_TOP,
    "test_stage6_identity_contract": R_TOP,
    "test_stage6_write_recovery": R_TOP,
    "test_storage_live_reader": R_TOP,
    "test_storage_readonly_side_files": R_TOP,
    "test_storage_switch": R_TOP,
    "test_voice_auto_learn": R_TOP,
    "test_voice_fingerprints_quality": R_TOP,
    "test_voice_profile_compat": R_TOP,
    "test_voice_sqlite": R_TOP,
    "test_voice_worker_update": R_TOP,
    "test_whisper_ct2": R_TOP,
    "test_workflow_transitions": R_TOP,
    "test_write_outcomes": R_TOP,
    "test_stage5_listening": R_HELPER,
    "test_voice_selection": R_HELPER,
    "test_buildinfo": R_LAZY,
    "test_conspect_header": R_LAZY,
    "test_lab_analyze": R_LAZY,
    "test_lab_experiment": R_LAZY,
    "test_p4_provider": R_LAZY,
}


# ---------------------------------------------------------------------------------------------------------------
# Разбор исходника
# ---------------------------------------------------------------------------------------------------------------

def _stems(directory):
    if not directory.is_dir():
        return set()
    return {p.stem for p in directory.glob("*.py")}


def _is_func(node):
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))


def _is_const(node, value):
    return isinstance(node, ast.Constant) and node.value == value


def _environ_ref(node):
    """os.environ, environ или строка "os.environ" (для patch.dict)."""
    return ((isinstance(node, ast.Attribute) and node.attr == "environ")
            or (isinstance(node, ast.Name) and node.id == "environ")
            or _is_const(node, "os.environ"))


def _dict_has_env(node):
    return isinstance(node, ast.Dict) and any(_is_const(k, ENV_NAME) for k in node.keys if k is not None)


def _args_set_env(call, skip=0):
    """В вызове есть значение для RUS_TRANSCRIBER_DATA: словарь с таким ключом или именованный аргумент."""
    return (any(_dict_has_env(a) for a in call.args[skip:]) or any(k.arg == ENV_NAME for k in call.keywords))


def _is_patch_ref(node):
    """patch или mock.patch / unittest.mock.patch (но не произвольный объект с методом patch)."""
    if isinstance(node, ast.Name):
        return node.id == "patch"
    return (isinstance(node, ast.Attribute) and node.attr == "patch"
            and ((isinstance(node.value, ast.Name) and node.value.id == "mock")
                 or (isinstance(node.value, ast.Attribute) and node.value.attr == "mock")))


def _is_env_write_call(call):
    """os.environ.setdefault / update с ключом RUS_TRANSCRIBER_DATA, os.putenv("RUS_TRANSCRIBER_DATA", …)."""
    f = call.func
    if not isinstance(f, ast.Attribute):
        return False
    if f.attr == "setdefault" and _environ_ref(f.value):
        return bool(call.args) and _is_const(call.args[0], ENV_NAME)
    if f.attr == "update" and _environ_ref(f.value):
        return _args_set_env(call)
    if f.attr == "putenv" and isinstance(f.value, ast.Name) and f.value.id == "os":
        return bool(call.args) and _is_const(call.args[0], ENV_NAME)
    return False


def _is_patch_dict_env(call):
    """mock.patch.dict(os.environ, {"RUS_TRANSCRIBER_DATA": …}): запись только на время with."""
    if not isinstance(call, ast.Call):
        return False
    f = call.func
    return (isinstance(f, ast.Attribute) and f.attr == "dict"
            and _is_patch_ref(f.value) and bool(call.args) and _environ_ref(call.args[0])
            and _args_set_env(call, skip=1))


def _is_env_write_target(target):
    return (isinstance(target, ast.Subscript) and _environ_ref(target.value) and _is_const(target.slice, ENV_NAME))


def _module_stem(dotted):
    """`core` → core; `tests.db_record` → db_record; `lab.lab_run` → lab_run; `tests` → None (сам пакет)."""
    parts = dotted.split(".")
    if parts[0] in PACKAGES:
        return parts[1] if len(parts) > 1 else None
    return parts[0]


def _import_stems(node):
    """Стемы модулей, которые загружает узел: import, from … import (в том числе пакеты tests/lab/tools и
    относительные), importlib.import_module("…"), __import__("…")."""
    if isinstance(node, ast.Import):
        return [s for s in (_module_stem(a.name) for a in node.names) if s]
    if isinstance(node, ast.ImportFrom):
        if node.level > 0:                       # from . import x / from .x import y: соседний модуль
            if node.module:
                return [node.module.split(".")[0]]
            return [a.name for a in node.names if a.name != "*"]
        if not node.module:
            return []
        if node.module in PACKAGES:              # from tests import db_record: имена — модули пакета
            return [a.name for a in node.names if a.name != "*"]
        stem = _module_stem(node.module)
        return [stem] if stem else []
    if isinstance(node, ast.Call):
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if name in ("import_module", "__import__") and node.args and isinstance(node.args[0], ast.Constant):
            value = node.args[0].value
            if isinstance(value, str) and value:
                stem = _module_stem(value)
                return [stem] if stem else []
    return []


def _patch_stem(node):
    """mock.patch("модуль.имя"): цель импортируется при запуске патча (лениво)."""
    if isinstance(node, ast.Call) and _is_patch_ref(node.func) and node.args:
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value:
            return _module_stem(first.value)
    return None


def _is_main_guard(node):
    """if __name__ == "__main__": — при импорте модуля не выполняется."""
    test = getattr(node, "test", None)
    return (isinstance(node, ast.If) and isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
            and test.left.id == "__name__" and len(test.comparators) == 1 and _is_const(test.comparators[0], "__main__"))


def _position(node, end=False):
    if end:
        return (getattr(node, "end_lineno", node.lineno), getattr(node, "end_col_offset", node.col_offset))
    return (node.lineno, node.col_offset)


def _execution_events(statements, defs, stack, prefix=()):
    """События, которые происходят при загрузке модуля, в порядке выполнения (сортировка по месту в файле):
    (место, вид, что, строка). Вид: 'mod' — импорт модуля (что — стем), 'env' — запись переменной, 'tempon' и
    'tempoff' — начало и конец `with mock.patch.dict(os.environ, {…})`. Тела функций не выполняются, кроме функций
    этого же файла, вызванных по имени на верхнем уровне: их события разворачиваются в месте вызова."""
    out = []

    def add(pos, kind, what, line):
        out.append((prefix + (pos,), kind, what, line))

    def visit(node):
        if isinstance(node, ast.Lambda):
            for d in node.args.defaults + [k for k in node.args.kw_defaults if k is not None]:
                visit(d)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in (node.decorator_list + node.args.defaults
                      + [k for k in node.args.kw_defaults if k is not None]):
                visit(d)
            return
        if _is_main_guard(node):
            for child in node.orelse:
                visit(child)
            return
        if hasattr(node, "lineno"):
            pos = _position(node)
            for stem in _import_stems(node):
                add(pos, "mod", stem, node.lineno)
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(_is_env_write_target(t) for t in targets):
                    add(_position(node, end=True), "env", ENV_NAME, node.lineno)
            if isinstance(node, ast.Call):
                if _is_env_write_call(node):
                    add(_position(node, end=True), "env", ENV_NAME, node.lineno)
                if isinstance(node.func, ast.Name) and node.func.id in defs and node.func.id not in stack:
                    out.extend(_execution_events(defs[node.func.id].body, defs, stack | {node.func.id},
                                                 prefix + (pos,)))
            if isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if _is_patch_dict_env(item.context_expr):
                        add(_position(item.context_expr, end=True), "tempon", ENV_NAME, node.lineno)
                        add(_position(node, end=True), "tempoff", ENV_NAME, node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child)

    for stmt in statements:
        visit(stmt)
    return out


def scan(source):
    """Что делает модуль: {'events': [(место, вид, что, строка)] в порядке выполнения при загрузке,
    'lazy': [(строка, стем)] — загрузки внутри функций и lambda и цели mock.patch("модуль.имя")}."""
    tree = ast.parse(source)
    defs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    events = sorted(_execution_events(tree.body, defs, frozenset()), key=lambda e: e[0])
    lazy = set()
    for node in ast.walk(tree):
        if _is_func(node):
            for inner in ast.walk(node):
                for stem in _import_stems(inner):
                    lazy.add((inner.lineno, stem))
        stem = _patch_stem(node)
        if stem:
            lazy.add((node.lineno, stem))
    return {"events": events, "lazy": sorted(lazy)}


# ---------------------------------------------------------------------------------------------------------------
# Какие модули тянут paths
# ---------------------------------------------------------------------------------------------------------------

def program_modules(root_dirs=PROGRAM_DIRS):
    """{стем: множество стемов, которые модуль загружает при импорте} по корню, lab/ и tools/."""
    names = set()
    for d in root_dirs:
        names |= _stems(d)
    graph = {}
    for d in root_dirs:
        if not d.is_dir():
            continue
        for path in d.glob("*.py"):
            try:
                info = scan(path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            deps = {what for _pos, kind, what, _line in info["events"]
                    if kind == "mod" and what in names and what != path.stem}
            graph.setdefault(path.stem, set()).update(deps)
    return graph


def touches_paths(graph):
    """Модули, чья загрузка по цепочке импортов загружает `paths` (в том числе сам `paths`).
    Наименьшая неподвижная точка: результат не зависит от порядка обхода и от циклов в графе."""
    result = {"paths"}
    changed = True
    while changed:
        changed = False
        for name, deps in graph.items():
            if name not in result and deps & result:
                result.add(name)
                changed = True
    return result


# ---------------------------------------------------------------------------------------------------------------
# Проверка модулей tests/
# ---------------------------------------------------------------------------------------------------------------

def analyse(sources, program):
    """sources — {стем тестового модуля: исходник}; program — множество стемов программы, тянущих paths.
    Возвращает {стем: {'violations': [описание…], 'perm': bool, 'exposes': bool}}.
    perm — к концу загрузки модуль записал переменную (сам или через помощника); exposes — он загрузил программу
    до записи (для служебных модулей без test_ это вина импортёра)."""
    scans = {name: scan(src) for name, src in sources.items()}
    result = {}
    in_progress = set()

    def resolve(name):
        if name in result:
            return result[name]
        if name in in_progress:          # цикл импортов: повторный импорт загружаемого модуля — не действие
            return None
        in_progress.add(name)
        perm, temp, first = False, 0, None

        def loaded_program(stem):
            """Что именно загружает импорт стема: имя для сообщения или None."""
            if stem in program:
                return stem
            if stem in scans and stem != name:
                sub = resolve(stem)
                if sub is not None and sub["exposes"]:
                    return f"{stem} (он грузит программу без папки данных)"
            return None

        for _pos, kind, what, line in scans[name]["events"]:
            if kind == "env":
                perm = True
            elif kind == "tempon":
                temp += 1
            elif kind == "tempoff":
                temp = max(0, temp - 1)
            elif kind == "mod":
                loaded = loaded_program(what)
                if loaded:
                    if not (perm or temp) and first is None:
                        first = (line, loaded)
                elif what in scans and what != name:
                    sub = resolve(what)
                    if sub is not None and sub["perm"]:
                        perm = True            # общий помощник: он записал переменную при импорте
        violations = []
        if first:
            violations.append(f"строка {first[0]}: загрузка {first[1]} до задания {ENV_NAME}")
        elif not perm:
            for line, stem in scans[name]["lazy"]:
                loaded = loaded_program(stem)
                if loaded:
                    violations.append(f"строка {line}: ленивая загрузка {loaded}, а {ENV_NAME} на верхнем уровне "
                                      "не задан")
                    break
        result[name] = {"violations": violations, "perm": perm, "exposes": first is not None}
        in_progress.discard(name)
        return result[name]

    for name in sources:
        resolve(name)
    return result


def tests_sources(tests_dir=TESTS):
    out = {}
    for path in sorted(tests_dir.glob("*.py")):
        if path.resolve() == SELF or path.name == "__init__.py":
            continue
        try:
            out[path.stem] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return out


@functools.lru_cache(maxsize=1)
def violators():
    """{стем тестового модуля (test_*): первое нарушение} для модулей, которые запускаются сами."""
    program = touches_paths(program_modules())
    found = analyse(tests_sources(), program)
    return {name: info["violations"][0] for name, info in found.items()
            if name.startswith("test_") and info["violations"]}


# ---------------------------------------------------------------------------------------------------------------
# Тесты
# ---------------------------------------------------------------------------------------------------------------

PROGRAM = {"paths", "core", "hypotheses", "freeform", "lab_run"}
SET = "os.environ['RUS_TRANSCRIBER_DATA'] = 'x'\n"

# Начало tests/test_always_layer.py до коммита 410d16c (25.11.2026): программа импортируется без папки данных.
OLD_ALWAYS_LAYER = '''"""test_always_layer как был до 410d16c."""
import hashlib
import json
import re
import unittest
import uuid
from pathlib import Path
from unittest import mock

import numpy as np

import hypotheses
import hypstore
import paths
'''
FIXED_ALWAYS_LAYER = '''"""исправленный вид."""
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = tempfile.mkdtemp(prefix="rt-always-data-")
    atexit.register(shutil.rmtree, os.environ["RUS_TRANSCRIBER_DATA"], ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hypotheses
import paths
'''


def _check(sources, program=PROGRAM):
    found = analyse(sources, program)
    return {n: i["violations"] for n, i in found.items() if i["violations"]}


class DetectorOnSyntheticModules(unittest.TestCase):
    def test_case_of_25_11_is_red_and_fix_is_green(self):
        bad = _check({"test_always_layer": OLD_ALWAYS_LAYER})
        self.assertIn("test_always_layer", bad)
        self.assertIn("hypotheses", bad["test_always_layer"][0])
        self.assertEqual(_check({"test_always_layer": FIXED_ALWAYS_LAYER}), {})

    def test_env_after_first_import_is_a_violation(self):
        src = "import os\nimport paths\n" + SET
        self.assertIn("test_a", _check({"test_a": src}))

    def test_setdefault_update_putenv_before_import_are_fine(self):
        for body in ("os.environ.setdefault('RUS_TRANSCRIBER_DATA', d)\n",
                     "os.environ.update({'RUS_TRANSCRIBER_DATA': d})\n",
                     "os.environ.update(RUS_TRANSCRIBER_DATA=d)\n",
                     "os.putenv('RUS_TRANSCRIBER_DATA', d)\n"):
            src = "import os\nd = '1'\n" + body + "import core\n"
            self.assertEqual(_check({"test_a": src}), {}, body)

    def test_env_inside_uncalled_function_does_not_count(self):
        src = "import os\ndef setup():\n    " + SET + "import core\n"
        self.assertIn("test_a", _check({"test_a": src}))

    def test_import_in_try_or_if_at_top_level_counts(self):
        src = "try:\n    import core\nexcept ImportError:\n    core = None\nimport os\n" + SET
        self.assertIn("test_a", _check({"test_a": src}))

    def test_lazy_import_needs_env_somewhere_at_top_level(self):
        lazy = "import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        import freeform\n"
        self.assertIn("test_a", _check({"test_a": lazy}))
        ok = "import os\n" + SET + lazy.split("\n", 1)[1]
        self.assertEqual(_check({"test_a": ok}), {})

    def test_lazy_patch_and_import_module_count(self):
        for call in ("mock.patch('core.run')", "importlib.import_module('server')", "__import__('paths')"):
            src = (f"import unittest\nfrom unittest import mock\nimport importlib\nclass T(unittest.TestCase):\n"
                   f"    def test_x(self):\n        {call}\n")
            self.assertIn("test_a", _check({"test_a": src}, PROGRAM | {"server"}), call)

    def test_modules_without_program_are_not_touched(self):
        src = ("import ast\nimport json\nimport tempfile\nimport unittest\nfrom pathlib import Path\n"
               "import words\nclass T(unittest.TestCase):\n    def test_x(self):\n        import re\n        s = 'core'\n")
        self.assertEqual(_check({"test_a": src}), {})
        # строка с именем программы, комментарий и докстрока — не импорт
        src2 = '"""import core"""\n# import paths\nx = "import core"\n'
        self.assertEqual(_check({"test_b": src2}), {})

    def test_shared_helper_that_sets_env_protects_the_importer(self):
        helper = "import os\n" + SET + "import core\n"
        good = "import test_helper\nimport core\n"
        bad = "import core\nimport test_helper\n"
        self.assertEqual(_check({"test_helper": helper, "test_a": good}), {})
        self.assertIn("test_a", _check({"test_helper": helper, "test_a": bad}))

    def test_helper_that_loads_program_without_env_exposes_importer(self):
        helper = "import paths\n"                       # служебный модуль без папки данных (вроде db_record)
        a = "import os\n" + SET + "import helper\n"
        b = "import helper\n"
        self.assertEqual(_check({"helper": helper, "test_a": a}).get("test_a"), None)
        self.assertIn("test_b", _check({"helper": helper, "test_b": b}))

    def test_import_cycle_does_not_hang(self):
        res = _check({"test_a": "import test_b\n", "test_b": "import test_a\nimport core\n"})
        self.assertIn("test_b", res)

    # --- Terra, PR №291 (29.11.2026): по одной нарочной проверке на находку ---------------------------------

    def test_t291_1_package_and_relative_imports_are_resolved(self):
        helper = "import paths\n"
        for line in ("from tests import db_record", "import tests.db_record", "from . import db_record",
                     "from .db_record import isolate", "from tests.db_record import isolate"):
            self.assertIn("test_a", _check({"db_record": helper, "test_a": line + "\n"}), line)
        for line in ("from lab import lab_run", "import lab.lab_run", "from lab.lab_run import x"):
            self.assertIn("test_a", _check({"test_a": line + "\n"}), line)
        # с записью до импорта помощника — чисто, в любой записи импорта
        ok = "import os\n" + SET + "from tests import db_record\n"
        self.assertIsNone(_check({"db_record": helper, "test_a": ok}).get("test_a"))
        # пакет сам по себе и посторонний пакет — не программа
        self.assertEqual(_check({"test_a": "import tests\nfrom tests import test_nothing\nimport tests.nothing\n",
                                 "test_nothing": "x = 1\n"}), {})

    def test_t291_2_only_a_write_of_the_variable_counts(self):
        for body in ("x = os.environ.get('RUS_TRANSCRIBER_DATA')\n",         # чтение
                     "x = os.environ['RUS_TRANSCRIBER_DATA']\n",              # чтение
                     "x = 'RUS_TRANSCRIBER_DATA'\n",                          # просто строка
                     "if 'RUS_TRANSCRIBER_DATA' in os.environ:\n    pass\n",  # проверка наличия
                     "os.environ['OTHER'] = 'RUS_TRANSCRIBER_DATA'\n"):       # запись другой переменной
            self.assertIn("test_a", _check({"test_a": "import os\n" + body + "import core\n"}), body)
        self.assertEqual(_check({"test_a": '"""RUS_TRANSCRIBER_DATA"""\nimport os\n' + SET + "import core\n"}), {})

    def test_t291_2_order_inside_if_follows_execution(self):
        late = "import os\nif os.name:\n    import core\n    " + SET        # импорт раньше записи внутри if
        early = "import os\nif os.name:\n    " + SET + "import core\n"
        guard = "import os\nimport sys\nif 'paths' not in sys.modules:\n    " + SET + "import core\n"
        self.assertIn("test_a", _check({"test_a": late}))
        self.assertEqual(_check({"test_a": early}), {})
        self.assertEqual(_check({"test_a": guard}), {})

    def test_t291_3_class_body_and_called_function_run_at_load(self):
        in_class = "import os\nclass T:\n    import paths\n" + SET
        self.assertIn("test_a", _check({"test_a": in_class}))
        called = "import os\ndef boot():\n    import core\nboot()\n" + SET
        self.assertIn("test_a", _check({"test_a": called}))
        called_ok = "import os\ndef boot():\n    import core\n" + SET + "boot()\n"
        self.assertEqual(_check({"test_a": called_ok}), {})
        setup = "import os\ndef setup():\n    " + SET + "setup()\nimport core\n"        # запись внутри вызванной функции
        self.assertEqual(_check({"test_a": setup}), {})

    def test_t291_4_touches_paths_does_not_depend_on_order_or_cycles(self):
        import itertools
        items = [("a", {"b", "a2"}), ("b", {"a"}), ("c", {"b"}), ("a2", {"paths"}), ("paths", set())]
        results = {frozenset(touches_paths(dict(order))) for order in itertools.permutations(items)}
        self.assertEqual(results, {frozenset({"paths", "a", "b", "c", "a2"})})
        # цикл, ведущий к paths только через второго члена цикла
        self.assertEqual(touches_paths({"a": {"b"}, "b": {"a", "paths"}, "paths": set(), "z": {"y"}, "y": set()}),
                         {"paths", "a", "b"})

    def test_t291_5_chain_of_helpers_and_cycle_between_tests(self):
        h2 = "import os\n" + SET
        h1 = "import test_h2\n"                       # помощник через помощника: сам переменную не пишет
        a = "import test_h1\nimport core\n"
        self.assertEqual(_check({"test_h2": h2, "test_h1": h1, "test_a": a}), {})
        # цепочка, где никто не пишет переменную, — нарушение у каждого, кто грузит программу
        self.assertIn("test_a", _check({"test_h1": "import core\n", "test_a": "import test_h1\n"}))
        # цикл не скрывает загрузку и не считается защитой
        res = _check({"test_a": "import test_b\nimport core\n", "test_b": "import test_a\n"})
        self.assertIn("test_a", res)

    def test_t291_6_patch_dict_protects_only_inside_with(self):
        inside = "import os\nfrom unittest import mock\nwith mock.patch.dict(os.environ, {'RUS_TRANSCRIBER_DATA': 'x'}):\n    import core\n"
        after = inside + "import paths\n"
        self.assertEqual(_check({"test_a": inside}), {})
        self.assertIn("test_a", _check({"test_a": after}))

    def test_t291_6_only_real_mock_patch_is_a_load(self):
        src = ("import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n"
               "        self.patch('core.run')\n        obj.patch('core.run')\n")
        self.assertEqual(_check({"test_a": src}), {})
        real = ("import unittest\nfrom unittest import mock\nclass T(unittest.TestCase):\n    def test_x(self):\n"
                "        with mock.patch('core.run'):\n            pass\n")
        self.assertIn("test_a", _check({"test_a": real}))

    def test_main_block_is_not_executed_on_import(self):
        src = "import os\nif __name__ == '__main__':\n    import core\n"
        self.assertEqual(_check({"test_a": src}), {})

    def test_touches_paths_is_transitive(self):
        graph = {"paths": set(), "core": {"paths"}, "server": {"core"}, "words": set(), "freeform": {"words"}}
        self.assertEqual(touches_paths(graph), {"paths", "core", "server"})


class RealRepository(unittest.TestCase):
    def test_paths_is_found_in_program(self):
        self.assertIn("paths", touches_paths(program_modules()))
        self.assertIn("core", touches_paths(program_modules()))

    def test_every_test_module_sets_data_dir_before_loading_the_program(self):
        found = violators()
        new = {n: why for n, why in found.items() if n not in ALLOWED}
        self.assertFalse(new, "модуль тестов загружает программу до задания RUS_TRANSCRIBER_DATA "
                              "(случай 25.11.2026, tests/test_always_layer.py). Задайте временную папку данных "
                              "до первого импорта программы (блок как в tests/test_always_layer.py) или "
                              f"импортируйте общий помощник первым:\n{new}")

    def test_allowed_list_has_no_stale_entries(self):
        found = violators()
        stale = sorted(n for n in ALLOWED if n not in found)
        self.assertFalse(stale, f"в ALLOWED нет нарушения — уберите записи из списка (список только сокращается): {stale}")


if __name__ == "__main__":
    unittest.main()
