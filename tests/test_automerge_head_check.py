"""automerge.yml: сливается только голова, принятая шлюзом для этого PR, или её штатное обновление от main.

Зачем: шлюз владельца (ops tools/pr-ready.sh N) ставит на принятую голову статус pr-gate/accepted/pr-N; задание
automerge.yml сливает PR напрямую с привязкой к голове и только если голова принята для этого PR
(docs/ci-automerge.md, «Сверка принятой головы»), а автослияние GitHub выключает. Отрицательная или нечитаемая
метка — не сливать. Тест вынимает скрипт шага из automerge.yml (функции — до строки «--- main part ---») и
запускает в bash с поддельным gh: GitHub не вызывается, данные синтетические. Фильтры --jq поддельный gh не
исполняет — он отдаёт уже отфильтрованный ответ (по контексту метки в фильтре); проверяется логика оболочки.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "automerge.yml"
STEP = "- name: Update or merge the passing PR"
MARKER = "# --- main part ---"

OWNER = "owner"
BOT = "github-actions[bot]"
H = "a" * 40          # принятая шлюзом голова
U1 = "b" * 40         # обновление H от main
U2 = "c" * 40         # обновление U1 от main
M = "d" * 40          # коммит main
X = "e" * 40          # коммит чужой ветки, не из main
Y = "f" * 40          # коммит в ветку после принятия
OK = "success " + OWNER


def find_bash():
    """Git Bash на Windows (не bash.exe из System32 — это WSL), bash из PATH в остальных системах."""
    if os.name == "nt":
        candidates = []
        git = shutil.which("git")
        if git:
            root = Path(git).resolve().parent.parent
            candidates += [root / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"]
        candidates.append(Path(r"C:\Program Files\Git\bin\bash.exe"))
        for c in candidates:
            if c.is_file():
                return str(c)
        return None
    return shutil.which("bash")


BASH = find_bash()


def step_script(full=False):
    """Скрипт шага без отступа YAML: функции до строки MARKER или (full) весь."""
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == STEP)
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run + 1]) - len(lines[run + 1].lstrip())
    body = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        if line.strip().startswith(MARKER) and not full:
            return "\n".join(body)
        body.append(line[indent:])
    if not full:
        raise AssertionError("в шаге automerge.yml нет строки " + MARKER)
    return "\n".join(body)


def sq(text):
    return "'" + text.replace("'", "'\\''") + "'"


def commit(sha, author, parent1, parent2, committer="web-flow", verified="true", parents="2"):
    """Ответ gh на чтение коммита (после --jq)."""
    return ("api repos/o/r/commits/%s " % sha, "echo %s" % sq(" ".join((author, committer, verified, parents,
                                                                         parent1, parent2))))


def plain(sha):
    """Обычный коммит (не обновление от main)."""
    return commit(sha, OWNER, M, "-", committer=OWNER, verified="false", parents="1")


def mark(sha, answer, pr=7):
    """Метка шлюза PR pr на коммите sha (контекст pr-gate/accepted/pr-N в фильтре): строки статусов этого
    контекста со всех страниц, новые первыми; None — ошибка API. Метки, которой нет в ответах, на коммите нет
    (пустой ответ)."""
    command = "return 1" if answer is None else "printf '%%s\\n' %s" % " ".join(sq(x) for x in answer.split("\n"))
    return (("api --paginate repos/o/r/commits/%s/statuses" % sha, 'pr-gate/accepted/pr-%d"' % pr), command)


def compare_to_main(sha, status):
    return ("api repos/o/r/compare/%s...main " % sha, "echo %s" % status)


@unittest.skipUnless(BASH, "нужен bash (Git Bash на Windows)")
# .github не входит в поставку: в установленной копии (selfcheck.py) проверять нечего
@unittest.skipUnless((WORKFLOW.parents[2] / ".git").exists(), "нет Git-копии: .github не поставляется (установленная копия)")
class HeadCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def run_bash(self, answers, body, sweep="", full=False, event=""):
        """answers — пары (начало строки аргументов gh или кортеж её кусков по порядку, команда bash);
        первое совпадение отвечает."""
        cases = "\n".join("    %s*) %s ;;" % ("*".join(sq(x) for x in (p if isinstance(p, tuple) else (p,))), c)
                          for p, c in answers)
        script = "\n".join([
            "set -eo pipefail",
            "REPOSITORY=o/r CODE_OWNER=%s GH_TOKEN=t SWEEP=%s UPDATE_TOKEN=''" % (OWNER, sq(sweep)),
            "TESTED_SHA='' READY_PR='' TESTS_CONCLUSION=''",
            event,
            "MAX_ROUNDS=5 WATCH_MINUTES=60 RETRY_SECONDS=300",
            # паузы не ждём; зациклившееся наблюдение обрывается с кодом 3
            "SLEEPS=0",
            "sleep() { SLEEPS=$((SLEEPS + 1)); [ \"$SLEEPS\" -lt 100 ] || { echo 'endless loop' >&2; exit 3; }; }",
            "gh() {",
            "  printf '%s\\n' \"$*\" >> gh.log",
            "  case \"$*\" in",
            cases,
            "    'api --paginate repos/o/r/commits/'*'/statuses?per_page=100 '*) ;;",
            "    *) echo \"unexpected gh $*\" >&2; return 1 ;;",
            "  esac",
            "}",
            "touch gh.log",
            body,
            step_script(full) if full else "",
        ]) + "\n"
        if not full:
            script = script.replace("touch gh.log\n", step_script() + "\ntouch gh.log\n", 1)
        (self.tmp / "case.sh").write_text(script, encoding="utf-8", newline="\n")
        result = subprocess.run([BASH, "case.sh"], cwd=self.tmp, capture_output=True, text=True,
                                encoding="utf-8", timeout=60)
        log = (self.tmp / "gh.log").read_text(encoding="utf-8") if (self.tmp / "gh.log").exists() else ""
        return result, log

    def accepted(self, answers, sha, pr=7):
        result, _ = self.run_bash(answers, "if head_accepted %d %s; then echo ACCEPTED; else echo REJECTED; fi"
                                  % (pr, sha))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().splitlines()[-1] == "ACCEPTED"

    # --- head_accepted ---

    def test_marked_head_is_accepted(self):
        self.assertTrue(self.accepted([mark(H, OK)], H))

    def test_mark_of_another_pr_does_not_accept(self):
        # T343-3: метка принадлежит паре «PR — голова»; та же голова в PR 7 не принята.
        answers = [mark(H, OK, pr=8), plain(H)]
        self.assertTrue(self.accepted(answers, H, pr=8))
        self.assertFalse(self.accepted(answers, H, pr=7))

    def test_update_of_marked_head_is_accepted(self):
        answers = [mark(H, OK), commit(U1, BOT, H, M), commit(U2, OWNER, U1, M), compare_to_main(M, "ahead")]
        self.assertTrue(self.accepted(answers, U1))
        self.assertTrue(self.accepted(answers, U2))

    def test_update_identical_to_main_is_accepted(self):
        answers = [mark(H, OK), commit(U1, OWNER, H, M), compare_to_main(M, "identical")]
        self.assertTrue(self.accepted(answers, U1))

    def test_negative_or_unreadable_mark_on_update_stops_the_chain(self):
        # T343-4: failure или ошибка чтения на самом обновлении — отказ, а не старая метка родителя.
        base = [mark(H, OK), commit(U1, OWNER, H, M), compare_to_main(M, "ahead")]
        for answer in ("failure " + OWNER, "error " + OWNER, "pending " + OWNER, "success " + BOT, None):
            with self.subTest(answer=answer):
                self.assertFalse(self.accepted([mark(U1, answer)] + base, U1))

    def test_all_pages_of_statuses_are_read_latest_first(self):
        # R343-2: метка читается со всех страниц (--paginate); первая строка — последний статус контекста.
        base = [plain(H)]
        self.assertFalse(self.accepted([mark(H, "failure %s\nsuccess %s" % (OWNER, OWNER))] + base, H))
        self.assertTrue(self.accepted([mark(H, "success %s\nfailure %s" % (OWNER, OWNER))] + base, H))
        result, log = self.run_bash([mark(H, OK)], "head_accepted 7 %s" % H)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("api --paginate repos/o/r/commits/%s/statuses?per_page=100" % H, log)

    def test_revoked_mark_on_marked_head_rejects_its_updates(self):
        answers = [mark(H, "failure " + OWNER), commit(U1, OWNER, H, M), compare_to_main(M, "ahead")]
        self.assertFalse(self.accepted(answers, U1))

    def test_unmarked_commit_after_acceptance_is_rejected(self):
        self.assertFalse(self.accepted([plain(Y)], Y))

    def test_branch_merged_in_not_from_main_is_rejected(self):
        # Слияние чужой ветки через API merges токеном владельца: тот же вид, но второй родитель не из main.
        answers = [mark(H, OK), commit(Y, OWNER, H, X), compare_to_main(X, "diverged")]
        self.assertFalse(self.accepted(answers, Y))

    def test_compare_error_is_rejected(self):
        answers = [mark(H, OK), commit(Y, OWNER, H, M), ("api repos/o/r/compare/", "return 1")]
        self.assertFalse(self.accepted(answers, Y))

    def test_mark_by_actions_token_or_not_success_is_rejected(self):
        for answer in ("success " + BOT, "failure " + OWNER):
            with self.subTest(answer=answer):
                self.assertFalse(self.accepted([mark(H, answer), plain(H)], H))

    def test_api_errors_are_rejected(self):
        self.assertFalse(self.accepted([("api repos/o/r/commits/", "return 1")], H))

    def test_update_by_someone_else_or_unsigned_is_rejected(self):
        base = [mark(H, OK), compare_to_main(M, "ahead")]
        self.assertFalse(self.accepted(base + [commit(U1, "eve", H, M)], U1))
        self.assertFalse(self.accepted(base + [commit(U1, OWNER, H, M, verified="false")], U1))
        self.assertFalse(self.accepted(base + [commit(U1, OWNER, H, M, committer=OWNER)], U1))

    def test_chain_longer_than_ten_updates_is_rejected(self):
        shas = ["%040x" % (i + 1) for i in range(13)]
        answers = [mark(shas[0], OK)]
        answers += [commit(shas[i], OWNER, shas[i - 1], M) for i in range(1, 13)] + [compare_to_main(M, "ahead")]
        self.assertTrue(self.accepted(answers, shas[10]))
        self.assertFalse(self.accepted(answers, shas[12]))

    def test_update_commit_ok_requires_given_author_and_parent(self):
        answers = [commit(U1, BOT, H, M), compare_to_main(M, "ahead")]
        result, _ = self.run_bash(answers, "\n".join([
            "update_commit_ok %s %s %s && echo OK1" % (U1, H, sq(BOT)),
            "update_commit_ok %s %s %s || echo NO2" % (U1, H, OWNER),
            "update_commit_ok %s %s %s || echo NO3" % (U1, Y, sq(BOT)),
        ]))
        self.assertEqual(result.stdout.split(), ["OK1", "NO2", "NO3"], result.stderr)

    # --- handle_pr / merge_pr / disable_auto ---

    def pr_answers(self, auto="false", merge="return 0"):
        return [
            ("pr view 7 --repo o/r --json state ", "cat state"),
            ("pr view 7 --repo o/r --json isDraft ", "echo false"),
            ("pr view 7 --repo o/r --json isCrossRepository ", "echo false"),
            ("pr view 7 --repo o/r --json headRefOid ", "cat head"),
            ("pr view 7 --repo o/r --json mergeStateStatus ", "echo CLEAN"),
            ("pr view 7 --repo o/r --json autoMergeRequest ", "echo %s" % auto),
            ("pr merge 7 --repo o/r --disable-auto", "return 0"),
            ("pr merge 7 --repo o/r --squash --match-head-commit ", merge),
            ("api repos/o/r/compare/main...", "echo 0"),
        ]

    def handle(self, answers, head, sweep=""):
        return self.run_bash(answers, "echo OPEN > state; echo %s > head\nhandle_pr 7 %s" % (head, head), sweep=sweep)

    def test_accepted_head_is_merged_directly_with_head_binding(self):
        result, log = self.handle([mark(H, OK)] + self.pr_answers(merge="echo MERGED > state"), H)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr merge 7 --repo o/r --squash --match-head-commit " + H, log)
        self.assertNotIn("--auto", log)
        self.assertNotIn("--admin", log)

    def test_auto_merge_is_turned_off_also_on_accepted_head(self):
        # T343-2: сливает только задание; включённое автослияние выключается и на принятой голове.
        result, log = self.handle([mark(H, OK)] + self.pr_answers(auto="true", merge="echo MERGED > state"), H)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr merge 7 --repo o/r --disable-auto", log)
        self.assertLess(log.index("--disable-auto"), log.index("--squash"))

    def test_unaccepted_head_is_not_merged_and_auto_merge_is_turned_off(self):
        answers = [plain(Y)] + self.pr_answers(auto="true")
        for sweep in ("", "1"):
            with self.subTest(sweep=sweep):
                (self.tmp / "gh.log").unlink(missing_ok=True)
                result, log = self.handle(answers, Y, sweep=sweep)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("--squash", log)
                self.assertIn("pr merge 7 --repo o/r --disable-auto", log)
                self.assertIn("not merged", result.stdout)

    def test_auto_merge_off_is_left_alone(self):
        result, log = self.handle([plain(Y)] + self.pr_answers(auto="false"), Y)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--disable-auto", log)
        self.assertNotIn("--squash", log)

    def test_scheduled_pass_turns_off_auto_merge_on_head_without_green_tests(self):
        # T343-2: проход по расписанию выключает автослияние и у PR, чьи Tests ещё не прошли.
        answers = self.pr_answers(auto="true") + [
            ("pr list --repo o/r --state open", "echo '7 %s'" % Y),
            ("run list --repo o/r --workflow tests.yml --commit %s" % Y, "echo in_progress"),
        ]
        result, log = self.run_bash(answers, "", sweep="1", full=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr merge 7 --repo o/r --disable-auto", log)
        self.assertNotIn("--squash", log)

    def test_failed_tests_event_turns_off_auto_merge_first(self):
        # R343-1: завершение неуспешных Tests — выключить автослияние у PR с этой головой и выйти.
        answers = self.pr_answers(auto="true") + [("pr list --repo o/r --state open", "echo 7")]
        for conclusion in ("failure", "cancelled"):
            with self.subTest(conclusion=conclusion):
                (self.tmp / "gh.log").unlink(missing_ok=True)
                result, log = self.run_bash(answers, "", full=True,
                                            event="TESTED_SHA=%s TESTS_CONCLUSION=%s" % (Y, conclusion))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("pr merge 7 --repo o/r --disable-auto", log)
                self.assertNotIn("--squash", log)
                self.assertNotIn("run list", log)

    def test_ready_event_turns_off_auto_merge_before_waiting_for_tests(self):
        # R343-1: снятие черновика при идущих Tests — автослияние выключается до выхода.
        answers = self.pr_answers(auto="true") + [
            ("pr list --repo o/r --state open", "echo 7"),
            ("run list --repo o/r --workflow tests.yml --commit %s" % Y, "echo in_progress"),
        ]
        result, log = self.run_bash(answers, "", full=True, event="TESTED_SHA=%s READY_PR=7" % Y)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pr merge 7 --repo o/r --disable-auto", log)
        self.assertLess(log.index("--disable-auto"), log.index("run list"))
        self.assertNotIn("--squash", log)

    def test_list_error_does_not_skip_the_ready_pr(self):
        # L343-1: сбой первого gh pr list — снятый с черновика PR всё равно выключен и идёт штатным путём.
        answers = [
            ("pr view 7 --repo o/r --json autoMergeRequest ", "cat auto"),
            ("pr merge 7 --repo o/r --disable-auto", "echo false > auto"),
            (("pr list --repo o/r --state open", "--json number,headRefOid --jq"), "return 1"),
            ("pr list --repo o/r --state open", "echo 7"),
            ("run list --repo o/r --workflow tests.yml --commit %s" % H, "echo success"),
            mark(H, OK),
        ] + self.pr_answers(merge="echo MERGED > state")
        result, log = self.run_bash(answers, "echo true > auto; echo OPEN > state; echo %s > head" % H,
                                    full=True, event="TESTED_SHA=%s READY_PR=7" % H)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::error::Open PRs with head %s could not be listed" % H, result.stdout)
        self.assertIn("PR #7: auto-merge turned off", result.stdout)
        self.assertLess(log.index("--disable-auto"), log.index("pr list"))
        self.assertIn("pr merge 7 --repo o/r --squash --match-head-commit " + H, log)

    def test_auto_merge_that_stays_on_is_an_error(self):
        # Выключение подтверждается чтением; не выключилось — ::error, а не тихий успех.
        answers = self.pr_answers(auto="true")
        result, _ = self.run_bash(answers, "disable_auto 7")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::error::PR #7: auto-merge could not be turned off", result.stdout)

    def test_new_head_while_watching_turns_off_auto_merge(self):
        # GitHub ещё не сливает (отказ), в ветку приходит Y: наблюдение выключает автослияние и выходит.
        answers = [mark(H, OK), plain(Y)]
        answers += self.pr_answers(auto="true", merge="echo %s > head; return 1" % Y)
        result, log = self.handle(answers, H)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.count("--squash"), 1)
        self.assertGreaterEqual(log.count("--disable-auto"), 2)
        self.assertIn("new commit " + Y, result.stdout)

    def test_revoked_mark_before_merge_stops_it(self):
        # T343-4: метку отозвали (failure) после первой сверки — перед слиянием она читается снова.
        flip = ('n=$(( $(cat mc 2>/dev/null || echo 0) + 1 )); echo $n > mc; '
                '[ $n -le 1 ] && echo %s || echo %s' % (sq(OK), sq("failure " + OWNER)))
        answers = [(mark(H, OK)[0], flip)] + self.pr_answers()
        result, log = self.handle(answers, H)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--squash", log)
        self.assertIn("no longer accepted", result.stdout)

    def test_merge_pr_refuses_unaccepted_head(self):
        result, log = self.run_bash([plain(Y)] + self.pr_answers(),
                                    "echo %s > head\nrc=0; merge_pr 7 %s || rc=$?\necho rc=$rc" % (Y, Y))
        self.assertIn("rc=1", result.stdout, result.stderr)
        self.assertNotIn("--squash", log)


if __name__ == "__main__":
    unittest.main()
