"""Устройство кода: новых кругов импорта и обращений к закрытым именам чужих модулей быть не должно.

Нынешнее положение записано в `tools/structure_baseline.json` (исключения); список можно только сокращать.
Если тест красный на настоящем коде — прочитайте сообщение: оно говорит, что исправить. Проверка механизма
идёт на выдуманных модулях во временной папке. В копии без `tools/` тесты пропускаются.
"""
import contextlib
import io
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
BASELINE = TOOLS / "structure_baseline.json"
AVAILABLE = (TOOLS / "check_structure.py").is_file()    # нет инструмента — установленная копия: пропуск


def _load():
    sys.path.insert(0, str(TOOLS))
    try:
        import check_structure
    finally:
        sys.path.remove(str(TOOLS))
    return check_structure


@unittest.skipUnless(AVAILABLE, "нет tools/check_structure.py (установленная копия)")
class RealCode(unittest.TestCase):
    def test_no_new_cycles_or_private_access(self):
        self.assertTrue(BASELINE.is_file(), "нет tools/structure_baseline.json: инструмент есть, а список исключений удалён — "
                                            "верните файл (проверка без него не работает)")
        cs = _load()
        new, stale = cs.compare(cs.analyze(ROOT), cs.load_baseline())
        self.assertEqual([], new, "\n" + "\n".join(new))
        self.assertEqual([], stale, "\n" + "\n".join(stale))


@unittest.skipUnless(AVAILABLE, "нет tools/check_structure.py (установленная копия)")
class Mechanism(unittest.TestCase):
    """Выдуманные модули: проверяем, что проверка ловит то, что должна, и не ловит лишнего."""

    @classmethod
    def setUpClass(cls):
        cls.cs = _load()

    def tree(self, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, text in files.items():
            (Path(tmp.name) / name).write_text(text, encoding="utf-8")
        return tmp.name

    @staticmethod
    def empty():
        return {"cycle_edges": set(), "private_access": {}}

    def test_one_way_imports_are_fine(self):
        root = self.tree({"a.py": "import b\n", "b.py": "import c\n", "c.py": "X = 1\n"})
        self.assertEqual({"cycle_edges": [], "private_access": {}, "ambiguous": []}, self.cs.analyze(root))

    def test_function_level_import_closes_cycle(self):
        root = self.tree({"a.py": "import b\n", "b.py": "def f():\n    from a import g\n"})
        current = self.cs.analyze(root)
        self.assertEqual(["a -> b", "b -> a"], current["cycle_edges"])
        new, stale = self.cs.compare(current, self.empty())
        self.assertEqual(2, len(new))
        self.assertEqual([], stale)
        self.assertIn("круге импортов", new[0])

    def test_new_link_inside_existing_group_is_new(self):
        files = {"a.py": "import b\n", "b.py": "import a\nimport c\n", "c.py": "import a\n"}
        baseline = {"cycle_edges": {"a -> b", "b -> a"}, "private_access": {}}
        new, _ = self.cs.compare(self.cs.analyze(self.tree(files)), baseline)
        self.assertEqual(2, len(new))                    # b -> c и c -> a вошли в круг
        self.assertTrue(any("b -> c" in line for line in new))

    def test_private_access_found_and_alias_followed(self):
        root = self.tree({"a.py": "import b\nimport c as cc\nb._x()\ncc._y\n", "b.py": "", "c.py": ""})
        self.assertEqual({"a.py -> b._x": 1, "a.py -> c._y": 1}, self.cs.analyze(root)["private_access"])

    def test_private_access_ignores_own_module_dunder_and_unimported_names(self):
        root = self.tree({
            "a.py": "import b\nb.__version__\nb.public\nb_._z\nlocal = object()\nlocal._w\n",
            "b.py": "import b as me\nme._own\n",
        })
        self.assertEqual({}, self.cs.analyze(root)["private_access"])

    def test_private_access_is_new_and_has_fix_hint(self):
        root = self.tree({"a.py": "import b\nb._x()\n", "b.py": ""})
        new, _ = self.cs.compare(self.cs.analyze(root), self.empty())
        self.assertEqual(1, len(new))
        self.assertIn("a.py -> b._x", new[0])
        self.assertIn("публичн", new[0])

    def test_stale_baseline_line_fails(self):
        root = self.tree({"a.py": "import b\n", "b.py": ""})
        baseline = {"cycle_edges": {"a -> b", "b -> a"}, "private_access": {"a.py -> b._x": 1}}
        new, stale = self.cs.compare(self.cs.analyze(root), baseline)
        self.assertEqual([], new)
        self.assertEqual(3, len(stale))
        self.assertTrue(all("Удалите" in line for line in stale))

    def test_second_use_of_same_private_name_is_new(self):
        root = self.tree({"a.py": "import b\nb._x()\ndef f():\n    b._x()\n", "b.py": ""})
        current = self.cs.analyze(root)
        self.assertEqual({"a.py -> b._x": 2}, current["private_access"])
        new, stale = self.cs.compare(current, {"cycle_edges": set(), "private_access": {"a.py -> b._x": 1}})
        self.assertEqual(1, len(new))
        self.assertIn("было 1, стало 2", new[0])
        self.assertEqual([], stale)

    def test_fewer_uses_than_in_baseline_fails_with_new_number(self):
        root = self.tree({"a.py": "import b\nb._x()\n", "b.py": ""})
        new, stale = self.cs.compare(self.cs.analyze(root), {"cycle_edges": set(), "private_access": {"a.py -> b._x": 3}})
        self.assertEqual([], new)
        self.assertEqual(1, len(stale))
        self.assertIn("Уменьшите число до 1", stale[0])

    def test_same_alias_in_different_functions_is_resolved_by_scope(self):
        root = self.tree({
            "a.py": "def f():\n    import b as m\n    m._x()\ndef g():\n    import c as m\n    m._y()\n    m._y()\n",
            "b.py": "", "c.py": ""})
        current = self.cs.analyze(root)
        self.assertEqual({"a.py -> b._x": 1, "a.py -> c._y": 2}, current["private_access"])
        self.assertEqual([], current["ambiguous"])

    def test_function_scope_beats_module_scope_and_parameter_is_not_a_module(self):
        root = self.tree({
            "a.py": "import b\ndef f():\n    import c as b\n    b._x()\ndef g(b):\n    b._y()\ndef h():\n    b._z()\n",
            "b.py": "", "c.py": ""})
        self.assertEqual({"a.py -> c._x": 1, "a.py -> b._z": 1}, self.cs.analyze(root)["private_access"])

    def test_one_name_for_different_modules_in_one_scope_is_reported(self):
        root = self.tree({"a.py": "def f():\n    import b as m\n    import c as m\n    m._x()\n", "b.py": "", "c.py": ""})
        current = self.cs.analyze(root)
        self.assertEqual(["a.py: m"], current["ambiguous"])
        new, _ = self.cs.compare(current, self.empty())
        self.assertEqual(1, len(new))
        self.assertIn("неоднозначное", new[0])

    def test_main_exit_codes(self):
        root = self.tree({"a.py": "import b\nb._x()\n", "b.py": ""})
        baseline = Path(root) / "baseline.json"
        baseline.write_text('{"cycle_edges": [], "private_access": {}}\n', encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, self.cs.main(["--root", root, "--baseline", str(baseline)]))
            baseline.write_text('{"cycle_edges": [], "private_access": {"a.py -> b._x": 1}}\n', encoding="utf-8")
            self.assertEqual(0, self.cs.main(["--root", root, "--baseline", str(baseline)]))


if __name__ == "__main__":
    unittest.main()
