"""Проверка устройства кода: новые круговые импорты и обращения к закрытым именам чужих модулей.

Читает `*.py` корня через `ast`, программу не импортирует и ничего не пишет. Нынешнее положение —
в `tools/structure_baseline.json` (исключения); их список можно только сокращать. Запуск:
`python tools/check_structure.py` (код 1 — есть новое или устаревшее исключение);
`--print-current` печатает нынешнее положение в формате исключений.
Не ловит `from x import _имя` и `getattr(x, "_имя")` (вне плана 30.11.2026).
"""
import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "structure_baseline.json"


def _is_dunder(name):
    return name.startswith("__") and name.endswith("__")


def _scan(tree, mods):
    """Один обход файла: (модули корня, которые он подключает; обращения `имя._атрибут`, уже разобранные по областям).

    Имя, под которым подключён модуль (`import x [as y]`), видно в своей функции и во вложенных; ищется от
    внутренней области к внешней (тело класса считается частью объемлющей области). Если в найденной области под
    одним именем подключены разные модули корня — обращение неоднозначно и вернётся в списке `ambiguous`."""
    targets, scopes, attrs = set(), [(None, {})], []
    stack = [(tree, 0)]
    while stack:
        node, sid = stack.pop()
        for ch in ast.iter_child_nodes(node):
            child_sid = sid
            if isinstance(ch, ast.Import):
                for a in ch.names:
                    top = a.name.split(".")[0]
                    targets.add(top)
                    scopes[sid][1].setdefault(a.asname or top, set()).add(top)
            elif isinstance(ch, ast.ImportFrom):
                if ch.level == 0 and ch.module:
                    targets.add(ch.module.split(".")[0])
                for a in ch.names:
                    scopes[sid][1].setdefault(a.asname or a.name, set()).add("")   # имя занято не модулем корня
            elif isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = ch.args
                params = args.posonlyargs + args.args + args.kwonlyargs + [x for x in (args.vararg, args.kwarg) if x]
                scopes.append((sid, {p.arg: {""} for p in params}))    # параметр с именем модуля — не модуль
                child_sid = len(scopes) - 1
            elif isinstance(ch, ast.Attribute) and isinstance(ch.value, ast.Name) and ch.attr.startswith("_")                     and not _is_dunder(ch.attr):
                attrs.append((sid, ch.value.id, ch.attr))
            stack.append((ch, child_sid))
    found, ambiguous = [], set()
    for sid, var, attr in attrs:
        while sid is not None and var not in scopes[sid][1]:
            sid = scopes[sid][0]
        if sid is None:
            continue
        cand = scopes[sid][1][var]
        if len(cand) > 1 and cand & mods:
            ambiguous.add(var)
        elif len(cand) == 1 and next(iter(cand)) in mods:
            found.append((next(iter(cand)), attr))
    return targets & mods, found, ambiguous


def _cycle_groups(graph):
    """Группы модулей, замкнутые кругом (сильно связные компоненты из двух и более)."""
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 10000))
    index, low, stack, on_stack, result, counter = {}, {}, [], set(), [], [0]

    def visit(v):
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph[v]):
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            group = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                group.append(w)
                if w == v:
                    break
            if len(group) > 1:
                result.append(sorted(group))

    for v in sorted(graph):
        if v not in index:
            visit(v)
    return sorted(result)


def analyze(root):
    """Нынешнее положение: {"cycle_edges": ["a -> b", ...], "private_access": {"файл.py -> модуль._имя": число обращений},
    "ambiguous": ["файл.py: имя"]}; последнее не бывает в исключениях — это всегда проблема."""
    root = Path(root)
    files = {p.stem: p for p in root.glob("*.py")}
    mods = set(files)
    graph, private, ambiguous = {}, {}, set()
    for name, path in files.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        targets, found, amb = _scan(tree, mods)
        graph[name] = targets - {name}
        ambiguous.update(f"{path.name}: {var}" for var in amb)
        for target, attr in found:
            if target != name:
                key = f"{path.name} -> {target}.{attr}"
                private[key] = private.get(key, 0) + 1
    in_cycle = {m: g for g in _cycle_groups(graph) for m in g}
    edges = {f"{a} -> {b}" for a, deps in graph.items() for b in deps if a in in_cycle and in_cycle.get(b) is in_cycle[a]}
    return {"cycle_edges": sorted(edges), "private_access": dict(sorted(private.items())), "ambiguous": sorted(ambiguous)}


def load_baseline(path=BASELINE):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {"cycle_edges": set(data.get("cycle_edges", [])), "private_access": dict(data.get("private_access", {}))}


def compare(current, baseline):
    """(новое, устаревшее): тексты проблем для человека. Пусто и там и там — всё в порядке."""
    new, stale = [], []
    for edge in sorted(set(current["cycle_edges"]) - baseline["cycle_edges"]):
        new.append(f"новая связь в круге импортов: {edge}. Модули не должны импортировать друг друга по кругу: "
                   f"вынесите общее в третий модуль или передайте нужное параметром. Новая связь может втянуть в круг соседей: "
                   f"ищите среди перечисленных ту, что добавили вы.")
    for edge in sorted(baseline["cycle_edges"] - set(current["cycle_edges"])):
        stale.append(f"исключение для круга больше не нужно (связи нет или она вышла из круга): {edge}. "
                     f"Удалите эту строку из tools/structure_baseline.json.")
    for item, n in current["private_access"].items():
        was = baseline["private_access"].get(item, 0)
        if n > was:
            new.append(f"обращение к закрытому имени чужого модуля: {item}" + (f" (было {was}, стало {n})" if was else "") +
                       ". Имя с «_» — внутреннее: сделайте его публичным у владельца (без «_») или вызовите "
                       "существующую публичную функцию.")
    for item, was in sorted(baseline["private_access"].items()):
        n = current["private_access"].get(item, 0)
        if n < was:
            stale.append(f"исключение для закрытого имени устарело: {item} (в исключениях {was}, в коде {n}). " +
                         ("Удалите эту строку" if n == 0 else f"Уменьшите число до {n}") + " в tools/structure_baseline.json.")
    for item in current["ambiguous"]:
        new.append(f"неоднозначное имя модуля с обращением к закрытому имени: {item}. Под одним именем подключены разные "
                   f"модули корня: переименуйте одно из подключений, чтобы проверка видела, чьё имя вызывается.")
    return new, stale


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(ROOT), help="папка с модулями (по умолчанию корень программы)")
    ap.add_argument("--baseline", default=str(BASELINE), help="файл исключений")
    ap.add_argument("--print-current", action="store_true", help="напечатать нынешнее положение в формате исключений")
    args = ap.parse_args(argv)
    current = analyze(args.root)
    if args.print_current:
        print(json.dumps(current, ensure_ascii=False, indent=1))
        return 0
    new, stale = compare(current, load_baseline(args.baseline))
    for line in new + stale:
        print(line)
    return 1 if new or stale else 0


if __name__ == "__main__":
    sys.exit(main())
