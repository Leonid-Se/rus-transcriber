"""Разрезка `core.py` на модули: имена, порядок загрузки, свободные имена (перенос 1 — «голоса», перенос 2 — «экран»,
перенос 3 — «конфликты», перенос 4 — «применение ответов»).

`core.py` остаётся прослойкой: все прежние имена `core.X` работают, но каждое определено в одном месте — в новом
модуле (`core_voices.X.__module__ == "core_voices"`, `core.X is core_voices.X`). Всё, что новый модуль берёт из
`core.py` вне своего раздела, он берёт как `core.X` в момент вызова: так подмены `patch.object(core, "job_json")`
в тестах продолжают действовать. Модуль применения ответов не импортирует core. Каждый следующий перенос добавляет строку в SPLIT.
"""
import ast
import builtins
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import core

REPO = Path(__file__).resolve().parent.parent

# модуль -> имена, которые `core.py` переотдаёт под прежними названиями
SPLIT = {
    "core_apply": (
        "CoreError", "REFRESH_OUTCOMES", "_answer_item_sources", "_answer_revision_conflicts", "_answer_source_snapshot",
        "_answers_refreshed", "_answers_synced", "_apply_answers_files_locked", "_apply_answers_files_once",
        "_card_errors", "_legacy_anchor_conflicts", "_merge_free_reports", "_replace_open_cards", "_require_answers_written",
        "apply_answers_files", "refresh_unapplicable_cards",
    ),
    "core_voices": (
        "REFRESH_MEANINGS", "_speaker_voice_summary", "_voice_hash", "_voice_job_map", "_voice_vocab_context",
        "backup_voice_profile", "backup_voice_profiles", "preview_voice_learning", "prepare_voice_action",
        "revoke_voice_source", "set_voice_auto_learn", "set_voice_quality_policy", "start_voice_update",
        "voice_action_lines", "voice_profiles", "voice_quality", "voice_refresh_plan",
    ),
    "core_screen": (
        "_conspect_screen_sections", "prepare_restore_snapshot", "quote_repair_state", "quote_repair_view",
        "read_recording_revision", "recording_conspects", "recording_revisions", "restore_recording_revision",
        "workflow_list", "workflow_repair_quotes", "workflow_repair_quotes_info", "workflow_repair_quotes_prepare",
    ),
    "core_conflicts": (
        "CONFLICT_DIFF_CELLS", "CONFLICT_DIFF_WORK", "CONFLICT_PREVIEW_CHARS", "CONFLICT_SCOPES",
        "CONFLICT_SHOWN_CHARS", "CONFLICT_SHOWN_LINES", "_CONFLICT_COLUMNS", "_CONFLICT_SQL", "_KNOWN_CONFLICTS",
        "_WIDE_SPACES", "_ZERO_WIDTH", "_also_replaced", "_anchors", "_answer_confirmation_hash", "_conflict_facts",
        "_conflict_item", "_conflict_row", "_conflict_rows", "_copy_name", "_copy_problem",
        "_damaged_copies_warning", "_decode_copy", "_diff_lines", "_effect", "_eol_names", "_failure_reason",
        "_file_at", "_file_notes", "_file_outcome", "_file_words", "_invisible_note", "_is_journal_stop",
        "_journal_blockers", "_journal_reason", "_lines", "_listed_program_version", "_missing_text", "_next_step",
        "_not_written_warning", "_observed_bytes", "_present", "_program_version", "_queue_unfinished", "_real_case",
        "_recording_reference", "_refusal", "_replace_file", "_resolve_for_agent", "_same_object", "_set_stops",
        "_show_text", "_shown_file", "_stops_words", "_unresolvable_wait", "_view", "_waits_for",
        "_write_and_report", "backup_store", "confirm_review_answers", "conflict_copy", "explain_error",
        "find_recording_results", "inspect_backup", "list_all_conflicts", "list_conspect_conflicts",
        "list_document_conflicts", "prepare_answer_confirmation", "preview_conflict", "read_recording_result",
        "replace_conflict_file", "replacement_effect", "resolve_conspect_conflict", "resolve_document_conflict",
        "restore_from_backup", "retry_conflict_file", "say_error", "sync_recording_documents",
    ),
}


CORE_APPLY_RENAMES = {
    "apply_answers_files": "apply_answers",
    "_apply_answers_files_once": "_apply_once",
    "_apply_answers_files_locked": "_apply_locked",
}


def bound_names(tree):
    """Все имена, которые модуль где-либо связывает: импорты, def/class, присваивания, параметры, циклы и т. п."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
    return names


class CoreSplitTests(unittest.TestCase):
    def isolated_env(self, temp):
        return dict(os.environ, RUS_TRANSCRIBER_DATA=str(Path(temp) / "data"), TEMP=temp, TMP=temp,
                    PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")

    def run_python(self, code):
        with tempfile.TemporaryDirectory(prefix="core-split-") as temp:
            return subprocess.run([sys.executable, "-B", "-c", code], cwd=str(REPO), env=self.isolated_env(temp),
                                  capture_output=True, text=True, encoding="utf-8", timeout=120)

    def test_every_name_is_reachable_from_core_and_defined_once(self):
        for module_name, names in SPLIT.items():
            module = __import__(module_name)
            for name in names:
                with self.subTest(module=module_name, name=name):
                    module_name_for_call = CORE_APPLY_RENAMES.get(name, name)
                    self.assertTrue(hasattr(module, module_name_for_call), "нет в новом модуле")
                    moved = getattr(module, module_name_for_call)
                    self.assertIs(getattr(core, name), moved, "core.X не тот же объект")
                    owner = getattr(moved, "__module__", module_name)
                    self.assertEqual(owner, module_name, "остаточная копия или чужое определение")

    def test_core_source_has_no_definition_of_a_moved_name(self):
        tree = ast.parse((REPO / "core.py").read_text(encoding="utf-8"))
        defined = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        defined |= {target.id for node in tree.body if isinstance(node, ast.Assign)
                    for target in node.targets if isinstance(target, ast.Name)}
        for module_name, names in SPLIT.items():
            for name in names:
                with self.subTest(module=module_name, name=name):
                    self.assertNotIn(name, defined)

    def test_either_module_can_be_loaded_first_in_a_clean_process(self):
        for module_name, names in SPLIT.items():
            exports = [(name, CORE_APPLY_RENAMES.get(name, name)) for name in names]
            check = f"assert all(getattr(core, old) is getattr(m, new) for old, new in {exports!r}); print('ok')"
            for label, code in (
                    ("первым core", f"import core; import {module_name} as m; {check}"),
                    ("первым " + module_name, f"import {module_name} as m; import core; {check}"),
                    ("только core", "import core; print('ok')"),
                    ("только " + module_name, f"import {module_name}; print('ok')")):
                with self.subTest(module=module_name, order=label):
                    result = self.run_python(code)
                    self.assertEqual(result.returncode, 0, result.stderr[-800:])
                    self.assertIn("ok", result.stdout)

    def test_apply_mocks_target_the_module_where_the_names_are_used(self):
        # apply_answers_files здесь нет: это живое имя (его зовёт review_page, подменять его в тестах верно)
        names = {"_answer_source_snapshot", "_apply_answers_files_locked", "_apply_answers_files_once"}
        old_paths = {f"core.{name}" for name in names}
        stale = []
        for path in sorted((REPO / "tests").glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for call in ast.walk(tree):
                if not isinstance(call, ast.Call) or not call.args:
                    continue
                method = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
                target = call.args[0]
                if method == "patch" and isinstance(target, ast.Constant) and target.value in old_paths:
                    stale.append(f"{path.name}:{call.lineno}")
                if (method == "object" and isinstance(target, ast.Name) and target.id == "core"
                        and len(call.args) > 1 and isinstance(call.args[1], ast.Constant)
                        and call.args[1].value in names):
                    stale.append(f"{path.name}:{call.lineno}")
        self.assertEqual(stale, [], "Перенесите подмену из core в core_apply")

    def test_review_answers_import_orders(self):
        names = (
            "add_answers", "answer_states", "decisions", "free_answers", "match", "mark_applied",
            "preflight_answers", "remember_outcome_details",
        )
        check = f"assert all(getattr(pack, n) is getattr(answers, n) for n in {names!r}); print('ok')"
        for imports in ("import review_pack as pack; import review_answers as answers",
                        "import review_answers as answers; import review_pack as pack"):
            with self.subTest(imports=imports):
                result = self.run_python(f"{imports}; {check}")
                self.assertEqual(result.returncode, 0, result.stderr[-800:])
                self.assertIn("ok", result.stdout)

    def test_review_pack_recognize_starts_the_existing_worker(self):
        code = """
import os
from pathlib import Path
import review_pack

temp = Path(os.environ["TEMP"])
# The worker imports soundfile before opening the missing input. CI can run without audio packages.
(temp / "soundfile.py").touch()
os.environ["PYTHONPATH"] = str(temp)
missing = temp / "missing.wav"
assert not missing.exists()
assert review_pack.recognize_files([missing]) == {str(missing): ""}
print("ok")
"""
        result = self.run_python(code)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("ok", result.stdout)

    def test_new_module_takes_nothing_from_core_by_copy_and_has_no_free_names(self):
        for module_name in SPLIT:
            path = REPO / f"{module_name}.py"
            tree = ast.parse(path.read_text(encoding="utf-8"))
            bound = bound_names(tree) | set(dir(builtins)) | {"__file__", "__name__"}
            with self.subTest(module=module_name):
                # имя, определённое в core.py вне своего раздела, берётся как core.X, а не копируется
                copied = [node.lineno for node in ast.walk(tree)
                          if isinstance(node, ast.ImportFrom) and node.module == "core"]
                self.assertEqual(copied, [], f"from core import … (строки {copied}): подмена в тестах не подействует")
                free = sorted({node.id for node in ast.walk(tree)
                               if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                               and node.id not in bound})
                self.assertEqual(free, [], "имена не определены в модуле: берите их как core.X")
                # core.X должен существовать в core
                missing = sorted({node.attr for node in ast.walk(tree)
                                  if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                                  and node.value.id == "core" and isinstance(node.ctx, ast.Load)
                                  and not hasattr(core, node.attr)})
                self.assertEqual(missing, [], "у core нет таких имён")

    def test_new_module_uses_the_shared_core_error(self):
        for module_name in SPLIT:
            module = __import__(module_name)
            with self.subTest(module=module_name):
                if module_name == "core_apply":
                    self.assertIs(module.CoreError, core.CoreError)
                else:
                    self.assertFalse(hasattr(module, "CoreError"))

    def test_import_of_core_stays_last_in_the_new_module(self):
        # `import core` наверху файла ломает загрузку, когда первым загружен новый модуль
        for module_name in SPLIT:
            tree = ast.parse((REPO / f"{module_name}.py").read_text(encoding="utf-8"))
            with self.subTest(module=module_name):
                top = [i for i, node in enumerate(tree.body)
                       if isinstance(node, ast.Import) and any(a.name == "core" for a in node.names)]
                expected = [] if module_name == "core_apply" else [len(tree.body) - 1]
                self.assertEqual(top, expected)


if __name__ == "__main__":
    unittest.main()
