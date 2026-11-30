"""Шаг CI «Behavior changes» (план правил кодом, Б.5): изменения эталонов поведения между базой PR и его головой.

    python -B tests/behavior/changes.py [--base HEAD^1] [--head HEAD]

- печатает по каждому изменённому эталону «+N −M строк» и дифф — в журнал и в сводку задания
  (`GITHUB_STEP_SUMMARY`, если задана);
- в PR (`GITHUB_EVENT_NAME=pull_request` или `--pr`; описание PR — в `PR_BODY`, только через переменную
  окружения: текст недоверенный) падает с кодом 1, если изменённый или удалённый эталон не назван в разделе «Изменение поведения» описания PR с фразой, почему
  так правильно;
- удалённый эталон — ослабление проверки (R-07, Б.6): ошибка (код 1) и тогда, когда он назван в разделе; такой
  PR сливается только по слову владельца, а шаг его не удостоверяет;
- изменённое устройство эталонов (`tests/behavior/*.py`, `tests/test_behavior_golden.py`) — предупреждение: правка
  сценария или вывода может ослабить проверку и при неизменных `.txt`, смотреть глазами;
- новый эталон (в базе его нет) не требует раздела: дифф «до» пуст, приёмка смотрит его глазами (Б.5, п. 4);
- вне PR (push, расписание) только печатает.

Метка «[Ч]» в заголовке эталона — изменение «у человека»: перепроверка по правилу 26 обязательна (Б.6). Метка
берётся из обеих версий эталона: снятие метки в PR предупреждения не гасит.
Комментарии HTML (`<!-- … -->`) в описании PR не считаются: на странице PR их не видно.

Шаг не удостоверяет ни перепроверку по правилу 26, ни слово владельца: он показывает дифф и требует фразы
объяснения; это пишется в журнал и сводку каждого запуска, где есть изменения.
Программу не импортирует; git — только локально (diff, show)."""
import argparse
import os
import re
import subprocess
import sys

GOLDEN_DIR = "tests/behavior/golden/"
KIT_PATHS = ("tests/behavior/", "tests/test_behavior_golden.py")
NOT_CERTIFIED = ("шаг не удостоверяет ни перепроверку по правилу 26, ни слово владельца: он показывает дифф "
                 "эталонов и требует фразы объяснения в описании PR")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
SECTION = "Изменение поведения"
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_ID = re.compile(r"\bS\d{2}\b")


def git(*args):
    p = subprocess.run(["git", "-c", "core.quotePath=false", *args], capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.decode('utf-8', 'replace').strip()}")
    return p.stdout.decode("utf-8")


def changed(base, head):
    """[(статус A|M|D, ID)] эталонов, изменённых между base и head (без учёта переименований)."""
    out = []
    for line in git("diff", "--no-renames", "--name-status", base, head, "--", GOLDEN_DIR).splitlines():
        status, _, path = line.partition("\t")
        if path.startswith(GOLDEN_DIR) and path.endswith(".txt"):
            out.append((status[:1], path[len(GOLDEN_DIR):-len(".txt")]))
    return sorted(out, key=lambda r: r[1])


def kit_changed(base, head):
    """Изменённые файлы устройства эталонов (сценарии, вывод, тест), кроме самих эталонов."""
    out = git("diff", "--no-renames", "--name-only", base, head, "--", *KIT_PATHS).splitlines()
    return sorted(p for p in out if p and not p.startswith(GOLDEN_DIR))


def section_lines(body):
    """Строки раздела «Изменение поведения» описания PR (заголовок Markdown любого уровня; раздел — до следующего
    заголовка того же или более высокого уровня). Раздела нет — []."""
    text = _COMMENT.sub("", (body or "").replace("\r\n", "\n"))
    lines, level, out = text.split("\n"), None, []
    for line in lines:
        m = _HEADING.match(line)
        if m:
            if level is not None and len(m.group(1)) <= level:
                break
            if level is None and m.group(2).strip().rstrip(":").casefold() == SECTION.casefold():
                level = len(m.group(1))
                continue
        if level is not None:
            out.append(line)
    return out


def explained(body):
    """ID сценариев, названных в разделе «Изменение поведения» с объяснением: в строке с ID, кроме ID, есть
    не меньше трёх слов (одна фраза «почему так правильно»)."""
    ids = set()
    for line in section_lines(body):
        found = _ID.findall(line)
        if found and len(re.findall(r"[^\W\d_]{2,}", _ID.sub(" ", line))) >= 3:
            ids.update(found)
    return ids


def human_flag(text):
    first = (text or "").split("\n", 1)[0]
    return first.rstrip().endswith("[Ч]")


def counts(diff_text):
    plus = sum(1 for line in diff_text.splitlines() if line.startswith("+") and not line.startswith("+++"))
    minus = sum(1 for line in diff_text.splitlines() if line.startswith("-") and not line.startswith("---"))
    return plus, minus


def verdict(rows, body, in_pr, kit_files=()):
    """rows — [(статус, ID, дифф, «у человека» в базе или в голове)], kit_files — изменённое устройство эталонов
    -> (код, [(уровень, сообщение)])."""
    notes, code = [], 0
    named = explained(body) if in_pr else set()
    for path in kit_files:
        notes.append(("warning", f"{path}: изменено устройство эталонов — проверка может ослабнуть и при "
                                 f"неизменных эталонах, смотреть глазами (Б.6)"))
    for status, sid, _diff, human in rows:
        if status == "A":
            notes.append(("notice", f"{sid}: новый эталон — смотреть глазами (Б.5, п. 4)"))
            continue
        if status == "D":
            code = 1
            notes.append(("error", f"{sid}: эталон удалён — ослабление проверки (Б.6): сливать только по слову "
                                   f"владельца; шаг его не удостоверяет"))
        if human:
            notes.append(("warning", f"{sid}: изменение «у человека» [Ч] — перепроверка по правилу 26 (Б.6)"))
        if in_pr and status != "D" and sid not in named:
            code = 1
            notes.append(("error", f"{sid}: эталон {'удалён' if status == 'D' else 'изменён'}, а в описании PR нет "
                                   f"раздела «{SECTION}» со строкой «{sid} — почему так правильно»"))
    if rows or kit_files:
        notes.append(("notice", NOT_CERTIFIED))
    return code, notes


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", default="HEAD^1")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--pr", action="store_true", help="проверять раздел описания PR (в CI — по событию)")
    a = ap.parse_args(argv)
    in_pr = a.pr or os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")        # журнал CI — UTF-8 при любой кодовой странице консоли
    rows, summary = [], [f"### Behavior changes ({a.base} → {a.head})", ""]
    for status, sid in changed(a.base, a.head):
        path = f"{GOLDEN_DIR}{sid}.txt"
        diff_text = git("diff", "--no-renames", a.base, a.head, "--", path)
        sides = [side for side, present in ((a.base, status != "A"), (a.head, status != "D")) if present]
        human = any(human_flag(git("show", f"{side}:{path}")) for side in sides)   # снятие [Ч] не гасит
        rows.append((status, sid, diff_text, human))
        plus, minus = counts(diff_text)
        kind = {"A": "новый", "D": "удалён", "M": "изменён"}.get(status, status)
        summary += [f"- **{sid}**{' [Ч]' if human else ''}: {kind}, +{plus} −{minus} строк", "",
                    "```diff", diff_text.rstrip("\n"), "```", ""]
    if not rows:
        summary.append("Эталоны поведения не изменились.")
    kit_files = kit_changed(a.base, a.head)
    if kit_files:
        summary += ["", "Изменено устройство эталонов: " + ", ".join(f"`{p}`" for p in kit_files)]
    code, notes = verdict(rows, os.environ.get("PR_BODY", ""), in_pr, kit_files)
    summary += [""] + [f"- {level}: {text}" for level, text in notes]
    report = "\n".join(summary) + "\n"
    sys.stdout.write(report)
    for level, text in notes:
        print(f"::{level}::{text}")
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as f:
            f.write(report)
    return code


if __name__ == "__main__":
    sys.exit(main())
