"""Выбор модулей тестов для проверки PR: по изменённым файлам, с постоянным ядром и откатом к полному набору.

Запуск (из корня клона; в CI — скриптом из базового коммита поверх дерева PR, как tools/check_repo.py):

    python -B tests/select_tests.py --base HEAD^1 --head HEAD --out modules.txt
    python -B tests/run_parallel.py --modules-file modules.txt

В PR набор сокращается; полный набор и усиленный контроль идут на `main` раз в сутки (docs/ci-automerge.md).
Выбор — ядро ALWAYS и тесты «по теме» изменённых файлов:
  * изменённый или добавленный модуль тестов сам;
  * модули тестов, которые напрямую импортируют изменённый модуль (корня или вспомогательный из tests/);
  * модули тестов, импортирующие фасад core, если изменена его часть (модуль, который core импортирует на верхнем
    уровне: core_apply, core_screen, data_io…), — тесты зовут её функции через core;
  * модули тестов, в тексте которых названо имя изменённого файла (`rt.py`, `cards.html`, `install_stale_harness.ps1`);
  * при изменении документов (*.md) — модули, читающие документы (как шаг «только документы» в tests.yml).
Полный набор, если изменён общий механизм (FULL_MODULES, установщик, запускатель тестов, помощник эталонов,
настройки CI) или файл вне известных мест, а также при сбое git. Косвенная зависимость (тест импортирует модуль,
который импортирует изменённый) в PR не проверяется — её ловит ежедневный полный прогон.

Имя файла не подходит под `test*.py`: `discover` его не подхватывает. Программу не импортирует (только чтение и AST).
"""
import argparse
import ast
import fnmatch
import json
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path

# Всегда в PR: стражи всего репозитория (кодировка и BOM, устройство кода, переносимость, изоляция импорта, личные
# данные) и быстрый пакет алгоритма приоритета и сценариев человека (эталоны поведения, карточки, ответы).
ALWAYS = (
    "test_import_isolation_guard", "test_text_hygiene", "test_structure", "test_portability_guard",
    "test_repo_clean", "test_user_texts",
    "test_priority", "test_behavior_golden", "test_pack_append", "test_p3_workflow", "test_review_fixes",
)
# Модули, читающие docs/*.md и README.md (тот же список, что в шаге «только документы» tests.yml).
DOCS = ("test_text_hygiene", "test_user_texts", "test_agent_conspect_quote_marks", "test_screen_quote_marks",
        "test_long_parts", "test_repo_clean")
# Общий механизм хранения, путей, настроек и сборки: правка — полный набор до слияния.
FULL_MODULES = ("paths", "settings", "storage", "dbguard", "recordings", "jobslots", "buildinfo",
                # резервы, восстановление и копия резерва (core_conflicts: backup_store, restore_from_backup)
                "core_conflicts", "autobackup", "automirror")
# Фасады: тесты зовут функции частей через них (core.backup_store живёт в core_conflicts). Правка модуля, который
# фасад импортирует на верхнем уровне, выбирает и тесты, импортирующие фасад.
FACADES = ("core",)
# Файлы и папки, правка которых меняет сам способ проверки или установку: полный набор.
FULL_FILES = ("install.ps1", "tests/run_parallel.py", "tests/select_tests.py")
FULL_PREFIXES = (".github/", "tests/behavior/")
# Эталоны поведения (данные, не код помощника): их сверяет test_behavior_golden из ядра и шаг «Behavior changes».
GOLDEN = "tests/behavior/golden/"
# Где выбор по импорту и имени файла надёжен; документ *.md — в любой папке. Прочие места — полный набор.
KNOWN_TOPS = ("", "tests", "docs", "tools", "examples")
PATTERN = "test*.py"


def changed_files(root, base, head):
    """-> список путей (с удалёнными и обеими сторонами переименования) или None при сбое git."""
    try:
        r = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), "diff", "--no-renames",
                            "--name-only", base, head], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def test_modules(tests_dir):
    return sorted(p.stem for p in Path(tests_dir).iterdir()
                  if p.is_file() and p.suffix == ".py" and fnmatch.fnmatch(p.name, PATTERN))


def imported_names(text):
    """Имена верхнего уровня, которые модуль импортирует (import x, from x import y; без относительных)."""
    try:
        with warnings.catch_warnings():               # «invalid escape sequence» в чужих строках — не наше дело
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
    except SyntaxError:
        return None
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def top_level_imports(text):
    """Имена, которые модуль импортирует на верхнем уровне (не внутри функций): его реэкспорт."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            body = ast.parse(text).body
    except SyntaxError:
        return None
    names = set()
    for node in body:
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def mentions(text, name):
    """Имя файла названо в тексте отдельным словом (`rt.py`, но не `start.py`)."""
    return re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w-])", text) is not None


def select(root, files, *, durations=None):
    """-> (модули, полный ли набор, причины). Модули отсортированы; при полном наборе — все."""
    root = Path(root)
    tests_dir = root / "tests"
    every = test_modules(tests_dir)
    if files is None:
        return every, True, ["не удалось получить список изменённых файлов (git): полный набор"]
    if not files:
        return every, True, ["список изменённых файлов пуст: полный набор"]
    sources, imports, broken = {}, {}, []
    for m in every:
        text = (tests_dir / f"{m}.py").read_text(encoding="utf-8", errors="replace")
        sources[m] = text
        imports[m] = imported_names(text)
        if imports[m] is None:
            broken.append(m)
    chosen = {m: "ядро PR" for m in ALWAYS if m in sources}
    reasons, full = [], []
    # None — фасад не разобрался: правка любого модуля корня выбирает его импортёров (осторожно, не пропуск).
    reexports = {}
    for facade in FACADES:
        path = root / f"{facade}.py"
        if path.is_file():
            reexports[facade] = top_level_imports(path.read_text(encoding="utf-8", errors="replace"))

    def take(module, why):
        if module in sources and module not in chosen:
            chosen[module] = why

    for path in files:
        name = path.rsplit("/", 1)[-1]
        top = path.split("/", 1)[0] if "/" in path else ""
        stem = name[:-3] if name.endswith(".py") else None
        golden = path.startswith(GOLDEN) and "/" not in path[len(GOLDEN):]
        if path in FULL_FILES or (path.startswith(FULL_PREFIXES) and not golden):
            full.append(f"{path}: меняет способ проверки или установку")
            continue
        if not top and stem in FULL_MODULES:
            full.append(f"{path}: общий механизм (хранение, пути, настройки, сборка)")
            continue
        if top not in KNOWN_TOPS and not name.endswith(".md"):
            full.append(f"{path}: файл вне известных мест ({', '.join(t + '/' for t in sorted(KNOWN_TOPS) if t)} и корень)")
            continue
        if not top and name.startswith("."):
            full.append(f"{path}: настройка репозитория")
            continue
        if top == "tests" and path.count("/") == 1 and stem and fnmatch.fnmatch(name, PATTERN):
            take(stem, f"изменён сам ({path})")
            if not (tests_dir / name).exists():
                reasons.append(f"{path}: удалён")
        if name.endswith(".md"):
            for m in DOCS:
                take(m, f"читает документы ({path})")
        # Прямой импорт изменённого модуля: корня, tools/ или вспомогательного из tests/ (db_record.py и т. п.).
        if stem and (not top or (top in ("tests", "tools") and path.count("/") == 1)):
            for m in every:
                if imports[m] and stem in imports[m]:
                    take(m, f"импортирует {stem} ({path})")
        # Часть фасада (core_apply, core_screen, data_io…): тесты зовут её функции через фасад.
        if stem and not top:
            for facade, parts in reexports.items():
                if parts is None or stem in parts:
                    for m in every:
                        if imports[m] and facade in imports[m]:
                            take(m, f"зовёт {stem} через {facade} ({path})")
        # Имя файла в тексте теста: запуск rt.py, чтение cards.html, гарнитура .ps1, данные tests/*.json.
        keys = {name}
        if top == "tests" and path.count("/") >= 2:
            keys.add(path.split("/")[1])           # папка данных тестов: tests/legacy_samples/…
        for m in every:
            if any(mentions(sources[m], k) for k in keys):
                take(m, f"называет {name}")
    for m in broken:
        take(m, "не разбирается AST (запускается, чтобы упасть явно)")
    if full:
        return every, True, full
    secs = durations or {}
    total = sum(secs.get(m, 0.0) for m in every)
    part = sum(secs.get(m, 0.0) for m in chosen)
    reasons.insert(0, f"выбрано модулей: {len(chosen)} из {len(every)}"
                   + (f", по таблице длительностей {part:.0f} с из {total:.0f} с" if total else ""))
    reasons += [f"{m}: {why}" for m, why in sorted(chosen.items())]
    return sorted(chosen), False, reasons


def main(argv=None):
    ap = argparse.ArgumentParser(description="Выбор модулей тестов для PR по изменённым файлам")
    ap.add_argument("--base", required=True, help="база сравнения (в CI: HEAD^1 merge-коммита PR)")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent),
                    help="корень дерева, тесты которого выбираются (по умолчанию — репозиторий этого файла)")
    ap.add_argument("--out", required=True, help="файл со списком модулей, по одному в строке (для run_parallel.py)")
    args = ap.parse_args(argv)
    root = Path(args.root)
    try:
        table = json.loads((root / "tests" / "parallel_durations.json").read_text(encoding="utf-8"))
        durations = {k: float(v) for k, v in (table.get("modules") or {}).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        durations = {}
    modules, full, reasons = select(root, changed_files(root, args.base, args.head), durations=durations)
    Path(args.out).write_text("".join(m + "\n" for m in modules), encoding="utf-8", newline="\n")
    head = "Набор тестов PR: " + ("ПОЛНЫЙ" if full else "выборка по изменённым файлам")
    lines = [head] + ["  " + r for r in reasons]
    print("\n".join(lines))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### {head}\n\n" + "".join(f"- {r}\n" for r in reasons) + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    sys.exit(main())
