"""Выбор тестов PR (tests/select_tests.py): ядро, тесты изменённых файлов, откат к полному набору.

Проверки — на синтетическом «репозитории» во временной папке; плюс сверка ядра с настоящим набором.
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import select_tests as st

REAL_ROOT = Path(__file__).resolve().parent.parent


def remove_tree(path):
    """Удаляет папку, в том числе с `.git`: файлы объектов только для чтения Windows иначе не отдаёт (ignore_errors их оставлял)."""
    def clear_readonly(func, target, *_):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    shutil.rmtree(path, onerror=clear_readonly)


class Synthetic(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="rt-select-"))
        self.addCleanup(remove_tree, self.root)
        (self.root / "tests").mkdir()
        for name in st.ALWAYS + st.DOCS:
            self.make_test(name)
        self.write("tests/test_alpha.py", "import alpha\n")
        self.write("tests/test_beta.py", "from beta import x\n")
        self.write("tests/test_cli.py", "CMD = ['python', 'rt.py', 'start']\n")
        self.write("tests/test_page.py", "PAGE = ROOT / 'cards.html'\n")
        self.write("tests/test_harness.py", "H = 'install_stale_harness.ps1'\n")
        self.write("tests/test_helper_user.py", "import db_record\n")
        self.write("tests/test_samples.py", "S = TESTS / 'legacy_samples'\n")
        self.write("tests/test_deep.py", "import gamma\n")          # gamma импортирует alpha: косвенная зависимость
        self.write("tests/test_start.py", "X = 'start.py'\n")      # «start.py» — не «rt.py»

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def make_test(self, name, text="import unittest\n"):
        self.write(f"tests/{name}.py", text)

    def pick(self, *files):
        modules, full, reasons = st.select(self.root, list(files))
        return set(modules), full, reasons

    def extra(self, *files):
        modules, full, _ = self.pick(*files)
        self.assertFalse(full)
        return modules - set(st.ALWAYS)


class SelectionTests(Synthetic):
    def test_core_alone_when_nothing_relates_to_the_change(self):
        self.assertEqual(self.extra("lonely.py"), set())

    def test_changed_test_module_runs_itself(self):
        self.assertEqual(self.extra("tests/test_alpha.py"), {"test_alpha"})

    def test_direct_importers_of_a_changed_module_run(self):
        self.assertEqual(self.extra("alpha.py"), {"test_alpha"})
        self.assertEqual(self.extra("beta.py"), {"test_beta"})

    def test_indirect_dependency_is_left_to_the_daily_control(self):
        self.assertNotIn("test_deep", self.extra("alpha.py"))

    def test_file_named_in_a_test_selects_it_with_word_boundaries(self):
        self.assertEqual(self.extra("rt.py"), {"test_cli"})
        self.assertEqual(self.extra("cards.html"), {"test_page"})
        self.assertEqual(self.extra("tests/install_stale_harness.ps1"), {"test_harness"})
        self.assertEqual(self.extra("tests/legacy_samples/one.json"), {"test_samples"})

    def test_test_helper_module_selects_its_importers(self):
        self.assertEqual(self.extra("tests/db_record.py"), {"test_helper_user"})

    def test_documents_select_the_modules_that_read_them(self):
        self.assertEqual(self.extra("docs/guide-tests.md", "alpha.py"),
                         (set(st.DOCS) - set(st.ALWAYS)) | {"test_alpha"})

    def test_deleted_test_module_is_not_selected(self):
        modules, full, reasons = self.pick("tests/test_gone.py")
        self.assertFalse(full)
        self.assertNotIn("test_gone", modules)

    def test_shared_mechanism_installer_runner_and_ci_run_everything(self):
        every = set(st.test_modules(self.root / "tests"))
        for path in ("storage.py", "paths.py", "install.ps1", "tests/run_parallel.py", "tests/select_tests.py",
                     ".github/workflows/tests.yml", "tests/behavior/kit.py", "lab/x.py", "assets/logo.svg",
                     ".gitattributes"):
            modules, full, reasons = self.pick("alpha.py", path)
            self.assertTrue(full, path)
            self.assertEqual(modules, every, path)
            self.assertIn(path, reasons[0])

    def test_golden_files_tools_and_documents_elsewhere_do_not_force_the_full_suite(self):
        self.write("tests/test_tool.py", "import check_repo\nM = 'move_data.ps1'\n")
        self.assertEqual(self.extra("tests/behavior/golden/S01.txt"), set())
        self.assertEqual(self.extra("tools/check_repo.py"), {"test_tool"})
        self.assertEqual(self.extra("tools/move_data.ps1"), {"test_tool"})
        self.assertEqual(self.extra("lab/README.md"), set(st.DOCS) - set(st.ALWAYS))

    def test_part_of_the_core_facade_selects_the_tests_that_call_it_through_core(self):
        # T342-2: тест зовёт core.backup_store, а функция живёт в части core; лениво импортированное core — не часть
        self.write("core.py", "import core_part\nfrom core_screen import shown\n\n\ndef late():\n    import lazy_mod\n")
        self.write("tests/test_via_core.py", "import core\n")
        self.assertEqual(self.extra("core_part.py"), {"test_via_core"})
        self.assertEqual(self.extra("core_screen.py"), {"test_via_core"})
        self.assertEqual(self.extra("lazy_mod.py"), set())

    def test_unparsable_facade_selects_its_importers_for_any_root_module(self):
        self.write("core.py", "def (:\n")
        self.write("tests/test_via_core.py", "import core\n")
        self.assertEqual(self.extra("lonely.py"), {"test_via_core"})

    def test_backup_and_restore_run_everything(self):
        for path in ("core_conflicts.py", "autobackup.py", "automirror.py"):
            self.assertTrue(self.pick(path)[1], path)

    def test_unknown_or_empty_change_list_runs_everything(self):
        every = set(st.test_modules(self.root / "tests"))
        for files in (None, []):
            modules, full, _ = st.select(self.root, files)
            self.assertTrue(full)
            self.assertEqual(set(modules), every)

    def test_unparsable_test_module_is_run_to_fail_loudly(self):
        self.write("tests/test_broken.py", "def (:\n")
        self.assertEqual(self.extra("alpha.py"), {"test_alpha", "test_broken"})


@unittest.skipUnless(shutil.which("git"), "нужен git")
class GitAndCommandLineTests(Synthetic):
    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                       stdin=subprocess.DEVNULL)

    def test_command_line_reads_the_diff_and_writes_the_list(self):
        self.git("init", "-q")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
        self.write("alpha.py", "x = 1\n")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "change")
        out = self.root / "out.txt"
        self.assertEqual(st.main(["--root", str(self.root), "--base", "HEAD~1", "--head", "HEAD", "--out", str(out)]), 0)
        self.assertEqual(set(out.read_text(encoding="utf-8").split()), set(st.ALWAYS) | {"test_alpha"})
        # неизвестная база — сбой git — полный набор
        self.assertEqual(st.main(["--root", str(self.root), "--base", "no-such-ref", "--out", str(out)]), 0)
        self.assertEqual(set(out.read_text(encoding="utf-8").split()), set(st.test_modules(self.root / "tests")))


# .github не входит в поставку: в установленной копии (selfcheck.py) сверять с tests.yml нечего
@unittest.skipUnless((REAL_ROOT / ".git").exists(), "нет Git-копии: .github не поставляется (установленная копия)")
class RealSuiteTests(unittest.TestCase):
    def test_core_and_document_modules_exist_in_the_suite(self):
        real = set(st.test_modules(REAL_ROOT / "tests"))
        self.assertEqual(sorted(set(st.ALWAYS + st.DOCS) - real), [])

    def test_document_modules_match_the_documentation_only_step_of_the_workflow(self):
        workflow = (REAL_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        line = next(x for x in workflow.splitlines() if "python -B -m unittest -v test_text_hygiene" in x)
        self.assertEqual(sorted(line.split("unittest -v", 1)[1].split()), sorted(st.DOCS))

    def test_full_modules_are_program_modules(self):
        for name in st.FULL_MODULES + st.FACADES:
            self.assertTrue((REAL_ROOT / f"{name}.py").exists(), name)

    def test_backup_damaged_runs_for_every_part_of_core(self):
        # T342-2 на настоящем наборе: test_backup_damaged зовёт резервы через core
        parts = st.top_level_imports((REAL_ROOT / "core.py").read_text(encoding="utf-8"))
        self.assertIn("core_conflicts", parts)
        for part in sorted(parts - set(st.FULL_MODULES)):
            if (REAL_ROOT / f"{part}.py").exists():
                modules, full, _ = st.select(REAL_ROOT, [f"{part}.py"])
                self.assertTrue(full or "test_backup_damaged" in modules, part)
        self.assertTrue(st.select(REAL_ROOT, ["core_conflicts.py"])[1])

    def test_daily_gate_counts_exactly_the_two_control_steps_of_job_tests(self):
        # T342-1: daily-gate засчитывает контроль по двум шагам «Run unit tests (control …)» задания tests;
        # переименование шага или задания без правки запроса сделало бы пропуск невозможным или ложным
        workflow = (REAL_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        prefix = "Run unit tests (control "
        steps = [line.split("name:", 1)[1].strip() for line in workflow.splitlines()
                 if line.strip().startswith("- name: " + prefix)]
        self.assertEqual(len(steps), 2, steps)
        self.assertIn('startswith("' + prefix + '")', workflow)
        self.assertIn('select(.name == "tests" and .conclusion == "success")', workflow)
        self.assertIn(r'.event != \"pull_request\" and .conclusion == \"success\"', workflow)   # S342-1
        self.assertIn('[ "$done_steps" = "2" ]', workflow)
        self.assertIn("\n  tests:\n    name: tests\n", workflow)


if __name__ == "__main__":
    unittest.main()
