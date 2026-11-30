"""Эталонные сценарии поведения (план правил кодом, часть Б; шаг Ш-0б): выдача человеку и агенту текстом.

Каждый сценарий из `tests/behavior/scenarios.py` строится текущим кодом и сравнивается с файлом
`tests/behavior/golden/<ID>.txt`; при расхождении тест падает и печатает дифф. Эталон в базе PR — поведение
базового кода, поэтому дифф эталонов в PR и есть изменение поведения у человека; шаг CI «Behavior changes»
(`tests/behavior/changes.py`) требует для него раздела «Изменение поведения» в описании PR.

Перезапись — только явно и по ID: `python -B tests/behavior/render.py --write S05`.
Все данные синтетические; модели, ffmpeg и сеть не нужны."""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="rt-behavior-golden-")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
if "paths" not in sys.modules:
    os.environ["RUS_TRANSCRIBER_DATA"] = _TMP
sys.path.insert(0, str(Path(__file__).resolve().parent / "behavior"))

import changes  # noqa: E402
import kit  # noqa: E402
import render  # noqa: E402
import scenarios  # noqa: E402


class BehaviorGoldenTests(unittest.TestCase):
    maxDiff = None

    def check(self, sid):
        got = scenarios.render(sid)
        expected = render.read_golden(sid)
        self.assertIsNotNone(expected, f"нет эталона {sid}: python -B tests/behavior/render.py --write {sid}")
        if got != expected:
            self.fail(f"{sid}: поведение отличается от эталона (если так и должно быть — "
                      f"python -B tests/behavior/render.py --write {sid} и раздел «Изменение поведения» в PR)\n"
                      + render.diff(sid, expected, got))

    def test_every_golden_has_scenario(self):
        files = sorted(p.stem for p in kit.GOLDEN.glob("*.txt"))
        self.assertEqual(files, sorted(scenarios.SCENARIOS), "эталон без сценария или сценарий без эталона")

    def test_golden_files_are_utf8_lf_without_bom(self):
        for path in kit.GOLDEN.glob("*.txt"):
            with self.subTest(path.name):
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                self.assertNotIn(b"\r", raw)
                raw.decode("utf-8")


def _scenario_test(sid):
    def test(self):
        self.check(sid)
    test.__doc__ = f"Сценарий {sid} совпадает с эталоном tests/behavior/golden/{sid}.txt."
    return test


for _sid in scenarios.SCENARIOS:
    setattr(BehaviorGoldenTests, f"test_{_sid.lower()}", _scenario_test(_sid))


class NormalizeTests(unittest.TestCase):
    def test_internals_are_replaced(self):
        root = Path(tempfile.gettempdir()) / "behavior-x"
        text = (f"{root}\\a.json c:\\other\\b.wav 0f03d9a8-c3ad-4b4e-8517-816eea1d4dd5 20261129225325-09ef79 "
                "2026-11-29T15:53:25 ff495d418560439bb0eea20145400e93 (агент, 29.11 15:58)  ")
        self.assertEqual(kit.normalize(text, [root]),
                         "<папка>\\a.json <путь> <id> <версия пакета> <время> <hex> (агент, <дата время>)")


class ChangesStepTests(unittest.TestCase):
    """Шаг CI «Behavior changes»: раздел «Изменение поведения» описания PR и решение шага."""

    BODY = ("## Что сделано\n\nS05 тут не считается.\n\n## Изменение поведения\n\n"
            "- S05 — ответ после правки места теперь отклоняется с причиной, как в файловом режиме\n"
            "- S04\n\n### Подробно\n\nS06 — подраздел тоже часть раздела, тут объяснение есть\n\n"
            "## Проверки\n\nS17 — это уже другой раздел совсем\n")

    def test_section_ids_need_an_explanation(self):
        self.assertEqual(changes.explained(self.BODY), {"S05", "S06"})
        self.assertEqual(changes.explained(""), set())
        self.assertEqual(changes.explained("# Изменение поведения:\nS01 — так правильно по решению владельца"),
                         {"S01"})
        hidden = "## Изменение поведения\n\n<!-- S05 — так правильно, скрыто в комментарии -->\n<!-- S04 без конца"
        self.assertEqual(changes.explained(hidden), set())                    # комментарий HTML не виден в PR

    def test_verdict(self):
        rows = [("M", "S05", "", True), ("M", "S04", "", False), ("A", "S20", "", True), ("D", "S06", "", False)]
        code, notes = changes.verdict(rows, self.BODY, in_pr=True)
        self.assertEqual(code, 1)
        errors = [t for level, t in notes if level == "error"]
        # S04 без объяснения; S06 удалён — ошибка, хоть и объяснён (Б.6: только по слову владельца)
        self.assertEqual([t.split(":")[0] for t in errors], ["S04", "S06"])
        self.assertIn("S06: эталон удалён", errors[1])
        warnings = " ".join(t for level, t in notes if level == "warning")
        self.assertIn("S05: изменение «у человека»", warnings)
        notices = [t for level, t in notes if level == "notice"]
        self.assertIn("S20: новый эталон", " ".join(notices))
        self.assertIn(changes.NOT_CERTIFIED, notices)                          # шаг не удостоверяет слово
        self.assertEqual(changes.verdict(rows[:1], self.BODY, in_pr=True)[0], 0)
        self.assertEqual(changes.verdict(rows[3:], self.BODY, in_pr=False)[0], 1)   # удаление — и вне PR
        self.assertEqual(changes.verdict(rows[:3], "", in_pr=False)[0], 0)    # вне PR только печать
        code, notes = changes.verdict([], "", in_pr=True, kit_files=["tests/behavior/kit.py"])
        self.assertEqual(code, 0)
        self.assertIn("tests/behavior/kit.py: изменено устройство эталонов",
                      " ".join(t for level, t in notes if level == "warning"))
        self.assertEqual(changes.verdict([], "", in_pr=True), (0, []))

    def test_step_on_temporary_repository(self):
        """Шаг целиком (`changes.py --pr`) во временном репозитории: эталон изменён в голове (и снята метка [Ч]) — без раздела
        описания PR код 1, с разделом — 0; сводка задания с диффом пишется в GITHUB_STEP_SUMMARY."""
        with tempfile.TemporaryDirectory(prefix="behavior-changes-") as temp:
            repo = Path(temp) / "repo"
            golden = repo / "tests" / "behavior" / "golden"
            golden.mkdir(parents=True)

            def git(*args):
                subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                "-c", "commit.gpgsign=false", *args], cwd=repo, check=True, capture_output=True)
            git("init", "-q")
            (golden / "S04.txt").write_bytes("# S04 — цикл [Ч]\n\nприменено: 2\n".encode("utf-8"))
            git("add", "-A")
            git("commit", "-q", "-m", "base")
            # голова снимает метку [Ч]: предупреждение о перепроверке остаётся (метка берётся и из базы)
            (golden / "S04.txt").write_bytes("# S04 — цикл\n\nприменено: 1\n".encode("utf-8"))
            git("commit", "-q", "-am", "head")
            summary = Path(temp) / "summary.md"
            script = str(Path(changes.__file__).resolve())
            for body, code in (("## Что сделано\n\nправка", 1),
                               ("## Изменение поведения\n\nS04 — второй ответ больше не вносится, так решил владелец", 0)):
                with self.subTest(code=code):
                    env = dict(os.environ, PR_BODY=body, GITHUB_STEP_SUMMARY=str(summary))
                    env.pop("GITHUB_EVENT_NAME", None)
                    p = subprocess.run([sys.executable, "-B", script, "--pr"], cwd=repo, env=env,
                                       capture_output=True, text=True, encoding="utf-8")
                    self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                    self.assertIn("**S04** [Ч]: изменён, +2 −2 строк", p.stdout)
                    self.assertIn("::warning::S04: изменение «у человека» [Ч]", p.stdout)
                    self.assertIn("::notice::" + changes.NOT_CERTIFIED, p.stdout)
            text = summary.read_text(encoding="utf-8")
            self.assertIn("-применено: 2", text)
            self.assertIn("+применено: 1", text)

    def test_human_flag_and_counts(self):
        self.assertTrue(changes.human_flag("# S04 — Цикл [Ч]\n\n..."))
        self.assertFalse(changes.human_flag("# S01 — Два говорящих\n[Ч]"))
        self.assertEqual(changes.counts("--- a\n+++ b\n@@\n-x\n+y\n+z\n"), (2, 1))


if __name__ == "__main__":
    unittest.main()
