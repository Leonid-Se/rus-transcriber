"""Build provenance uses only a synthetic installation and Git repository."""
import ast
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import buildinfo

REPO = Path(__file__).resolve().parent.parent


def setUpModule():
    """An inherited GIT_DIR (hooks, rebase --exec) overrides git -C: never write to that repository."""
    environment = patch.dict(os.environ)
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    for name in [n for n in os.environ if n.upper().startswith("GIT_")]:
        del os.environ[name]


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "source"
        self.target = Path(self.tmp.name) / "target"
        self.source.mkdir()
        (self.source / "server.py").write_text('VERSION = "2099.1.1.1"\n', encoding="utf-8")
        (self.source / "cards.html").write_text("synthetic", encoding="utf-8")
        (self.source / "tools").mkdir()
        (self.source / "tools/check.py").write_text("# synthetic\n", encoding="utf-8")
        shutil.copytree(self.source, self.target)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.source), *args], check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def init_git(self):
        self.git("init", "-q")
        self.git("config", "user.name", "Synthetic")
        self.git("config", "user.email", "synthetic@example.invalid")
        self.git("add", ".")
        self.git("commit", "-qm", "synthetic")

    def test_unknown_without_git(self):
        got = buildinfo.identity(self.source)
        self.assertEqual(got["source_state"], "unknown")
        self.assertIsNone(got["commit"])
        self.assertEqual(got["release"], "2099.1.1.1")

    def test_app_layout_build_identity_matches_from_app_and_root(self):
        app = self.target / "app"
        app.mkdir()
        for name in self.target.iterdir():
            if name != app:
                name.rename(app / name.name)
        for name in buildinfo.INSTALL_ROOT_FILES:
            (self.source / name).write_text("synthetic", encoding="utf-8")
            shutil.copyfile(self.source / name, self.target / name)
        data = (Path(self.tmp.name) / "data").resolve()
        manifest = buildinfo.write_manifest(self.source, self.target, data_dir=data)
        self.assertEqual(manifest["layout"], buildinfo.INSTALL_LAYOUT)
        self.assertEqual(Path(manifest["data_dir"]), data)
        self.assertEqual(buildinfo.identity(self.target), buildinfo.identity(app))
        self.assertEqual(buildinfo.identity(app)["manifest_status"], "matched")
        self.assertEqual(buildinfo.installed_data_dir(app), data)
        with patch.dict(os.environ, {"RUS_TRANSCRIBER_DATA": str(data)}):
            buildinfo.verify_application_start(app)
        with patch.dict(os.environ, {"RUS_TRANSCRIBER_DATA": str(data / "stray")}):
            with self.assertRaisesRegex(SystemExit, "расходится"):
                buildinfo.verify_application_start(app)
        pending = self.target / buildinfo.INSTALL_OPERATION
        pending.touch()
        with self.assertRaisesRegex(SystemExit, "не завершена"):
            buildinfo.verify_application_start(app)
        pending.unlink()
        self.assertFalse(data.exists())
        moved = self.target.with_name("moved")
        self.target.rename(moved)
        with self.assertRaisesRegex(SystemExit, "Паспорт"):
            buildinfo.verify_application_start(moved / "app")
        moved.rename(self.target)
        self.assertEqual(buildinfo.identity(app)["payload_sha256"], buildinfo.identity(self.source)["payload_sha256"])
        (app / "cards.html").write_text("locally modified", encoding="utf-8")
        self.assertEqual(buildinfo.identity(app)["manifest_status"], "modified")

    def test_app_layout_rejects_an_overlapping_data_directory(self):
        with self.assertRaisesRegex(ValueError, "overlap"):
            buildinfo.write_manifest(self.source, self.target, data_dir=self.target / "data")
        self.assertFalse((self.target / buildinfo.MANIFEST).exists())

    def test_staged_application_copies_only_delivery_and_preserves_existing_app(self):
        (self.source / "buildinfo.py").write_text("# build identity", encoding="utf-8")
        (self.source / "install.ps1").write_text("# installer", encoding="utf-8")
        (self.source / "clip.transcript.md").write_text("outside delivery", encoding="utf-8")
        app = self.target / "app"
        app.mkdir()
        (app / "server.py").write_text("# previous build", encoding="utf-8")
        expected = buildinfo.delivery_hashes(self.source)
        del expected["install.ps1"]
        stage = self.target / "app.new"
        result = subprocess.run(
            [sys.executable, "-B", str(REPO / "buildinfo.py"), "--source", str(self.source),
             "--target", str(self.target), "--stage-app"],
            check=True, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.stdout.strip(), buildinfo.payload_hash(expected))
        self.assertEqual(buildinfo.delivery_hashes(stage), expected)
        self.assertEqual((app / "server.py").read_text(encoding="utf-8"), "# previous build")
        self.assertFalse((self.target / buildinfo.MANIFEST).exists())
        self.assertFalse((stage / "install.ps1").exists())
        self.assertFalse((stage / "clip.transcript.md").exists())

    def test_staged_application_refuses_occupied_stage(self):
        (self.source / "buildinfo.py").write_text("# build identity", encoding="utf-8")
        stage = self.target / "app.new"
        stage.mkdir()
        note = stage / "note.txt"
        note.write_text("keep", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            buildinfo.stage_application(self.source, self.target)
        self.assertEqual(list(stage.iterdir()), [note])
        self.assertEqual(note.read_text(encoding="utf-8"), "keep")

    def test_staged_application_refuses_a_worktree_and_a_linked_docs_tree(self):
        (self.source / "buildinfo.py").write_text("# build identity", encoding="utf-8")
        git_file = self.target / ".git"
        git_file.write_text("gitdir: synthetic", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Git working copy"):
            buildinfo.stage_application(self.source, self.target)
        self.assertFalse((self.target / "app.new").exists())
        git_file.unlink()
        docs = self.source / "docs"
        is_linked = buildinfo.is_redirected_path
        with patch.object(buildinfo, "is_redirected_path", side_effect=lambda path: path == docs or is_linked(path)):
            with self.assertRaisesRegex(ValueError, "linked delivery directory"):
                buildinfo.stage_application(self.source, self.target)
        self.assertFalse((self.target / "app.new").exists())

    def test_staged_application_does_not_accept_a_changed_source_file(self):
        (self.source / "buildinfo.py").write_text("# build identity", encoding="utf-8")
        def changed_copy(src, dst):
            if Path(src.name).name == "server.py":
                dst.write(b"different")
            else:
                dst.write(src.read())
        with patch.object(buildinfo.shutil, "copyfileobj", side_effect=changed_copy):
            with self.assertRaisesRegex(ValueError, "staged payload differs"):
                buildinfo.stage_application(self.source, self.target)
        self.assertFalse((self.target / "app").exists())
        self.assertFalse((self.target / buildinfo.MANIFEST).exists())

    def interrupted_stage(self):
        """app.new after a preparation interrupted mid-copy: one file truncated, one missing (T349-1)."""
        (self.source / "buildinfo.py").write_text("# build identity", encoding="utf-8")
        files = buildinfo.application_file_hashes(self.source)
        buildinfo.stage_application(self.source, self.target)
        stage = self.target / "app.new"
        (stage / "server.py").write_bytes(b"VERS")
        (stage / "tools/check.py").unlink()
        (self.target / buildinfo.INSTALL_OPERATION).write_text(
            json.dumps({"schema": 1, "action": "prepare-app"}), encoding="utf-8")
        return stage, files

    def test_interrupted_stage_is_completed_on_resume(self):
        stage, files = self.interrupted_stage()
        result = subprocess.run(
            [sys.executable, "-B", str(REPO / "buildinfo.py"), "--source", str(self.source),
             "--target", str(self.target), "--stage-app", "--resume"],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), buildinfo.payload_hash(files))
        self.assertEqual(buildinfo.delivery_hashes(stage), files)

    def test_interrupted_stage_is_not_reused_without_resume_or_preparation_record(self):
        stage, _ = self.interrupted_stage()
        with self.assertRaises(FileExistsError):
            buildinfo.stage_application(self.source, self.target)
        (self.target / buildinfo.INSTALL_OPERATION).write_text(
            json.dumps({"schema": 1, "action": "switch-app"}), encoding="utf-8")
        with self.assertRaises(FileExistsError):
            buildinfo.stage_application(self.source, self.target, resume=True)
        (self.target / buildinfo.INSTALL_OPERATION).unlink()
        with self.assertRaises(FileExistsError):
            buildinfo.stage_application(self.source, self.target, resume=True)
        self.assertEqual((stage / "server.py").read_bytes(), b"VERS")

    def test_resume_stops_on_a_file_outside_the_delivery(self):
        stage, _ = self.interrupted_stage()
        note = stage / "tools/note.txt"
        note.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "outside the delivery"):
            buildinfo.stage_application(self.source, self.target, resume=True)
        self.assertEqual(note.read_text(encoding="utf-8"), "keep")
        self.assertEqual((stage / "server.py").read_bytes(), b"VERS")

    def test_resume_rewrites_user_files_copied_from_app_and_drops_bytecode(self):
        """T349-4, S349-4: the switch had copied user files of app into app.new (one partly) before the break.

        A file whose path is in app is removed (the switch copies it again); so is Python bytecode (S349-2)."""
        stage, files = self.interrupted_stage()
        for root in (self.target / "app", stage):
            (root / "tools").mkdir(parents=True, exist_ok=True)
            (root / "tools/note.txt").write_text("user", encoding="utf-8")
            (root / "tools/long.txt").write_text("user text", encoding="utf-8")
        (stage / "tools/long.txt").write_text("user", encoding="utf-8")  # cut short by the break
        (stage / "__pycache__").mkdir()
        (stage / "__pycache__/server.cpython-313.pyc").write_bytes(b"bytecode")
        buildinfo.stage_application(self.source, self.target, resume=True)
        self.assertEqual(buildinfo.delivery_hashes(stage), files)
        for left in ("tools/note.txt", "tools/long.txt", "__pycache__/server.cpython-313.pyc"):
            self.assertFalse((stage / left).exists(), left)
        self.assertEqual((self.target / "app/tools/long.txt").read_text(encoding="utf-8"), "user text")

    def test_retry_from_a_changed_delivery_stops_with_its_own_code(self):
        """S349-3: the preparation record keeps the delivery it began with; a retry after git pull stops clearly."""
        stage, files = self.interrupted_stage()
        operation = self.target / buildinfo.INSTALL_OPERATION
        buildinfo.stage_application(self.source, self.target, resume=True)
        self.assertEqual(json.loads(operation.read_text(encoding="utf-8"))["application_sha256"],
                         buildinfo.payload_hash(files))
        (self.source / "tools/check.py").unlink()  # the next commit removed a file
        before = buildinfo.delivery_hashes(stage)
        result = subprocess.run(
            [sys.executable, "-B", str(REPO / "buildinfo.py"), "--source", str(self.source),
             "--target", str(self.target), "--stage-app", "--resume"],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, buildinfo.EXIT_DELIVERY_CHANGED, result.stderr)
        self.assertIn("delivery changed", result.stderr)
        self.assertEqual(buildinfo.delivery_hashes(stage), before)

    def test_preparation_records_its_delivery_before_app_new(self):
        (self.source / "buildinfo.py").write_text("# build identity", encoding="utf-8")
        operation = self.target / buildinfo.INSTALL_OPERATION
        operation.write_text(json.dumps({"schema": 1, "action": "prepare-app"}), encoding="utf-8")
        digest = buildinfo.stage_application(self.source, self.target)
        self.assertEqual(json.loads(operation.read_text(encoding="utf-8")),
                         {"schema": 1, "action": "prepare-app", "application_sha256": digest})

    def prepare_switch(self, *, update=False):
        target = self.target.with_name("publication")
        target.mkdir()
        data = target.with_name("data")
        (self.source / "buildinfo.py").write_text("# build identity", encoding="utf-8")
        if update:
            buildinfo.stage_application(self.source, target)
            (target / "app.new").rename(target / "app")
            buildinfo.write_manifest(self.source, target, data_dir=data)
            (self.source / "server.py").write_text('VERSION = "2099.1.1.2"', encoding="utf-8")
        digest = buildinfo.stage_application(self.source, target)
        return target, data, digest

    def test_app_switch_publishes_clean_app_with_launch_still_blocked(self):
        target, data, digest = self.prepare_switch()
        result = subprocess.run(
            [sys.executable, "-B", str(REPO / "buildinfo.py"), "--source", str(self.source),
             "--target", str(target), "--data-dir", str(data), "--begin-app-switch"],
            check=True, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.stdout.strip(), digest)
        self.assertFalse((target / "app.new").exists())
        self.assertFalse((target / "app.old").exists())
        self.assertFalse((target / buildinfo.MANIFEST).exists())
        journal = json.loads((target / buildinfo.INSTALL_OPERATION).read_text(encoding="utf-8"))
        self.assertEqual(journal["application_sha256"], digest)
        self.assertEqual(Path(journal["data_dir"]), data)
        self.assertIsNone(journal["previous_manifest_sha256"])
        with self.assertRaisesRegex(SystemExit, "не завершена"):
            buildinfo.verify_application_start(target / "app")
        self.assertFalse(data.exists())

    def test_app_switch_preserves_previous_app_and_passport_until_completion(self):
        target, data, digest = self.prepare_switch(update=True)
        passport = (target / buildinfo.MANIFEST).read_bytes()
        previous_content = (target / "app/server.py").read_bytes()
        self.assertEqual(buildinfo.begin_application_switch(self.source, target, data), digest)
        self.assertEqual((target / "app.old/server.py").read_bytes(), previous_content)
        self.assertEqual((target / "app/server.py").read_bytes(), (self.source / "server.py").read_bytes())
        self.assertEqual((target / buildinfo.MANIFEST).read_bytes(), passport)
        self.assertFalse(data.exists())

    def test_app_switch_returns_previous_app_on_second_rename_failure(self):
        target, data, _ = self.prepare_switch(update=True)
        passport = (target / buildinfo.MANIFEST).read_bytes()
        previous_content = (target / "app/server.py").read_bytes()
        rename = Path.rename

        def fail_second(directory, destination):
            if directory == target / "app.new":
                raise PermissionError("locked staging directory")
            return rename(directory, destination)

        with patch.object(Path, "rename", fail_second):
            with self.assertRaisesRegex(PermissionError, "locked staging directory"):
                buildinfo.begin_application_switch(self.source, target, data)
        self.assertEqual((target / "app/server.py").read_bytes(), previous_content)
        self.assertEqual((target / buildinfo.MANIFEST).read_bytes(), passport)
        self.assertTrue((target / "app.new/server.py").is_file())
        self.assertFalse((target / "app.old").exists())
        self.assertTrue((target / buildinfo.INSTALL_OPERATION).is_file())

    def test_app_switch_does_not_replace_an_existing_operation_record(self):
        target, data, _ = self.prepare_switch(update=True)
        operation = target / buildinfo.INSTALL_OPERATION
        operation.write_bytes(b"partial earlier write")
        previous_content = (target / "app/server.py").read_bytes()
        with self.assertRaises(FileExistsError):
            buildinfo.begin_application_switch(self.source, target, data)
        self.assertEqual(operation.read_bytes(), b"partial earlier write")
        self.assertEqual((target / "app/server.py").read_bytes(), previous_content)
        self.assertFalse((target / "app.old").exists())

    def test_app_switch_refuses_unknown_target_and_changed_payload_before_journaling(self):
        target, data, _ = self.prepare_switch()
        note = target / "unrelated.txt"
        note.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "occupied target"):
            buildinfo.begin_application_switch(self.source, target, data)
        self.assertEqual(note.read_text(encoding="utf-8"), "keep")
        note.unlink()
        (target / "app.new/server.py").write_text("# changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "staged payload differs"):
            buildinfo.begin_application_switch(self.source, target, data)
        self.assertFalse((target / "app").exists())
        self.assertFalse((target / buildinfo.INSTALL_OPERATION).exists())

    def test_rt_refuses_to_launch_from_an_inactive_application_before_data_access(self):
        for name in ("app.new", "app.old"):
            with self.subTest(name=name):
                app = self.target / name
                app.mkdir()
                for file_name in ("rt.py", "buildinfo.py", "paths.py"):
                    shutil.copyfile(REPO / file_name, app / file_name)
                data = self.target.with_name("data-" + name)
                with self.assertRaisesRegex(RuntimeError, "не активна"):
                    buildinfo.installed_data_dir(app)
                run = subprocess.run(
                    [sys.executable, "-B", str(app / "rt.py"), "--help"],
                    cwd=self.target, capture_output=True, text=True, encoding="utf-8", timeout=30,
                    env=dict(os.environ, RUS_TRANSCRIBER_DATA=str(data), PYTHONIOENCODING="utf-8"),
                )
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertIn("не активна", run.stderr)
                self.assertFalse(data.exists())

    def test_a_source_delivery_can_be_unpacked_under_a_reserved_application_name(self):
        source = self.target / "app.new"
        source.mkdir()
        (source / "install.ps1").write_text("# source installer", encoding="utf-8")
        self.assertEqual(buildinfo.installation_root(source), source)
        self.assertIsNone(buildinfo.installed_data_dir(source))
        buildinfo.verify_application_start(source)
        (self.target / buildinfo.MANIFEST).write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "не активна"):
            buildinfo.verify_application_start(source)

    def test_metadata_consumers_survive_missing_or_failing_buildinfo(self):
        import runinfo
        import selfcheck
        import worker
        def check_consumers():
            self.assertEqual(worker.asr_run_metadata()["build"]["source_state"], "unknown")
            self.assertEqual(runinfo.code_revision(self.source)["build"]["source_state"], "unknown")
            # database=False: тест о сведениях сборки, база установки ему не нужна (как П2-1)
            self.assertEqual(selfcheck.run(tests=False, repo=False, morph=False, database=False)["build"]["source_state"],
                             "unknown")
        with patch.object(buildinfo, "identity", side_effect=RuntimeError("synthetic failure")):
            check_consumers()
        with patch.dict(sys.modules, {"buildinfo": None}):
            check_consumers()

    def test_manifest_survives_install_without_git_and_detects_edit(self):
        self.init_git()
        sha = self.git("rev-parse", "HEAD")
        buildinfo.write_manifest(self.source, self.target)
        got = buildinfo.identity(self.target)
        self.assertEqual((got["commit"], got["source_state"], got["manifest_status"]),
                         (sha, "clean", "matched"))
        (self.target / "cards.html").write_text("modified", encoding="utf-8")
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "modified")
        self.assertEqual(buildinfo.identity(self.target)["source_state"], "dirty")

    def test_untracked_source_is_dirty(self):
        self.init_git()
        (self.source / "new.py").write_text("# new", encoding="utf-8")
        self.assertEqual(buildinfo.identity(self.source)["source_state"], "dirty")

    def test_copy_mismatch_fails(self):
        (self.target / "cards.html").unlink()
        with self.assertRaises(ValueError):
            buildinfo.write_manifest(self.source, self.target)
        self.assertFalse((self.target / buildinfo.MANIFEST).exists())

    def test_installed_manifest_has_no_local_paths(self):
        self.init_git()
        data = buildinfo.write_manifest(self.source, self.target)
        self.assertNotIn(str(self.source), json.dumps(data))
        self.assertNotIn(str(self.target), json.dumps(data))
        self.assertEqual(buildinfo.identity(self.target)["payload_sha256"], data["payload_sha256"])

    def test_manifest_does_not_read_supplied_paths(self):
        data = buildinfo.write_manifest(self.source, self.target)
        data["files"]["../../private"] = "0" * 64
        data["payload_sha256"] = buildinfo.payload_hash(data["files"])
        (self.target / buildinfo.MANIFEST).write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "modified")

    def test_invalid_manifest_is_unknown(self):
        (self.target / buildinfo.MANIFEST).write_text('{"schema":1}', encoding="utf-8")
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "invalid")
        self.assertIsNone(buildinfo.identity(self.target)["commit"])

    def test_ignored_data_and_worktrees_do_not_enter_payload(self):
        first = buildinfo.delivery_hashes(self.source)
        p = self.source / ".opencode/worktrees/task"
        p.mkdir(parents=True)
        (p / "server.py").write_text("private task", encoding="utf-8")
        (self.source / "config.json").write_text('{"private":true}', encoding="utf-8")
        self.assertEqual(buildinfo.delivery_hashes(self.source), first)

    def test_support_file_change_is_detected(self):
        buildinfo.write_manifest(self.source, self.target)
        (self.target / "tools/check.py").write_text("changed", encoding="utf-8")
        self.assertEqual(buildinfo.identity(self.target)["source_state"], "dirty")

    def test_installer_stages_delivery_with_buildinfo_and_checks_exit(self):
        text = (buildinfo.installation_root(REPO) / "install.ps1").read_text(encoding="utf-8-sig")
        step = text[text.index('Step "4/11"'):text.index('Step "5/11"')]
        self.assertIn('Join-Path $Source "buildinfo.py"', step)
        self.assertIn('"--source", $Source, "--target", $Target, "--stage-app"', step)
        # --resume only for a preparation record left by an earlier run (T349-1)
        self.assertIn('if ($layoutRecord.action -eq "prepare-app") { $stageArgs += "--resume" }', step)
        self.assertIn('& $manifestPython -B $buildTool @stageArgs', step)
        self.assertIn('$LASTEXITCODE -ne 0', step)
        self.assertNotIn('--prune', step)

    def test_repository_root_ships_tracked_program_files(self):
        if not (REPO / ".git").exists() or not shutil.which("git"):
            self.skipTest("no Git checkout (installed copy)")
        tracked = subprocess.run(["git", "-C", str(REPO), "ls-files"], check=True,
                                 capture_output=True, text=True, encoding="utf-8").stdout.split("\n")
        expected = {n for n in tracked if n and "/" not in n and (
            n.lower().endswith(buildinfo.PROGRAM_SUFFIXES) or n in buildinfo.FIXED_ROOT_FILES)}
        # An untracked root file here would be installed too: keep scratch work out of the root.
        self.assertEqual(set(buildinfo.root_files(REPO)), expected)
        self.assertLessEqual({"server.py", "worker.py", "buildinfo.py", "cards.html", "workflow.html",
                              "answer_phrases.tsv", "README.md", "install.ps1", "install-runtime.psm1", "runtime-versions.json",
                              "requirements-lock-windows.txt", "models-lock.json"}, expected)

    def test_new_root_module_ships_without_list_entry(self):
        for name in ("new_module.py", "new_table.tsv", "new_page.html"):
            (self.source / name).write_text("# synthetic\n", encoding="utf-8")
            shutil.copy2(self.source / name, self.target / name)
        data = buildinfo.write_manifest(self.source, self.target)
        self.assertLessEqual({"new_module.py", "new_table.tsv", "new_page.html"}, set(data["files"]))
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "matched")
        (self.target / "new_table.tsv").unlink()
        with self.assertRaises(ValueError):
            buildinfo.write_manifest(self.source, self.target)

    def test_non_program_root_files_do_not_ship(self):
        first = buildinfo.root_files(self.source)
        (self.source / "sub").mkdir()
        (self.source / "sub/inner.py").write_text("# synthetic", encoding="utf-8")
        (self.source / "folder.py").mkdir()
        for name in (".hidden.py", "заметка.html", "meeting.transcript.html", "Meeting.Transcript.tsv",
                     "notes.md", "config.json", "voices.json", "record.mp3"):
            (self.source / name).write_text("synthetic private", encoding="utf-8")
        self.assertEqual(buildinfo.root_files(self.source), first)
        self.assertEqual(set(buildinfo.root_files(self.source)), {"server.py", "cards.html"})
        self.assertFalse({n for n in buildinfo.delivery_hashes(self.source)
                          if "transcript" in n.lower() or n.startswith(("sub/", "."))})

    def test_linked_root_entry_is_refused_before_copy(self):
        real = buildinfo._link
        def linked_in(place):
            return lambda path: (path.name == "cards.html" and path.parent == place) or real(path)
        with patch.object(buildinfo, "_link", side_effect=linked_in(self.source)):
            self.assertIn("cards.html", buildinfo.root_files(self.source))
            with self.assertRaises(ValueError):
                buildinfo.list_root(self.source)
            with self.assertRaises(ValueError):
                buildinfo.delivery_hashes(self.source)
            code, out = self.list_root_cli("--source", str(self.source))
        self.assertEqual((code, out), (1, ""))
        with patch.object(buildinfo, "_link", side_effect=linked_in(self.target)):
            buildinfo.list_root(self.source)
            with self.assertRaises(ValueError):
                buildinfo.list_root(self.source, self.target)

    def list_root_cli(self, *args):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["buildinfo.py", *args, "--list-root"]), \
                redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            try:
                buildinfo.main()
                code = 0
            except SystemExit as stop:
                code = stop.code
        return code, stdout.getvalue()

    def test_list_root_prints_ascii_names_one_per_line(self):
        (self.source / "new_module.py").write_text("# synthetic", encoding="utf-8")
        (self.source / "записка.py").write_text("# synthetic", encoding="utf-8")
        code, out = self.list_root_cli("--source", str(self.source), "--target", str(self.target))
        self.assertEqual(code, 0)
        self.assertTrue(out.isascii())
        self.assertEqual(tuple(out.splitlines()), ("cards.html", "new_module.py", "server.py"))
        self.assertTrue(all(buildinfo.ROOT_NAME.fullmatch(n) for n in out.splitlines()))
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        self.assertEqual(self.list_root_cli("--source", str(empty)), (1, ""))

    def test_stale_root_file_in_installation_is_kept_and_not_reported(self):
        stale = self.target / "stale_module.py"
        stale.write_text("# left by an older version", encoding="utf-8")
        data = buildinfo.write_manifest(self.source, self.target)
        self.assertNotIn("stale_module.py", data["files"])
        self.assertTrue(stale.exists())
        got = buildinfo.identity(self.target)
        self.assertEqual(got["manifest_status"], "matched")
        self.assertEqual(got["payload_sha256"], data["payload_sha256"])
        (self.target / "cards.html").unlink()
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "modified")

    def test_buildinfo_uses_only_standard_library(self):
        tree = ast.parse((REPO / "buildinfo.py").read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names.add(node.module.split(".")[0])
        self.assertTrue(names)
        self.assertLessEqual(names, set(sys.stdlib_module_names), names - set(sys.stdlib_module_names))

    def test_uninstalled_docs_do_not_enter_payload(self):
        docs = self.source / "docs"
        docs.mkdir()
        (docs / "2026-11-20-code-audit.md").write_text("internal", encoding="utf-8")
        self.assertNotIn("docs/2026-11-20-code-audit.md",
                         buildinfo.delivery_hashes(self.source))

    def test_partial_support_install_matches_present_files(self):
        (self.target / "tools/check.py").unlink()
        data = buildinfo.write_manifest(self.source, self.target)
        self.assertNotIn("tools/check.py", data["files"])
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "matched")

    def test_missing_runtime_file_still_fails(self):
        (self.target / "server.py").unlink()
        with self.assertRaises(ValueError):
            buildinfo.write_manifest(self.source, self.target)

    def test_kept_extra_support_file_is_not_deleted_and_is_reported(self):
        extra = self.target / "tools/local-note.txt"
        extra.write_text("synthetic local addition", encoding="utf-8")
        buildinfo.write_manifest(self.source, self.target)
        self.assertTrue(extra.exists())
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "modified")

    def test_worktree_git_file_is_supported(self):
        self.init_git()
        linked = Path(self.tmp.name) / "linked"
        self.git("worktree", "add", "--detach", str(linked), "HEAD")
        self.assertTrue((linked / ".git").is_file())
        self.assertEqual(buildinfo.identity(linked)["commit"], self.git("rev-parse", "HEAD"))
        self.git("worktree", "remove", str(linked))


BOM = bytes([0xEF, 0xBB, 0xBF])  # what Windows PowerShell with code page 65001 puts before piped input


class ProgramCommandTests(unittest.TestCase):
    def test_command_form_follows_the_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "папка с пробелами и 'кавычкой'"
            root.mkdir()
            if os.name == "nt":
                self.assertEqual(f'python "{root / "rt.py"}"', buildinfo.program_command("rt.py", root))
            (root / "app").mkdir()
            (root / "app" / "paths.py").write_text("", encoding="utf-8")
            self.assertEqual(root / "app", buildinfo.application_dir(root))
            command = buildinfo.program_command("rt.py", root)       # частный Python установки и app\rt.py, абсолютно
            if os.name == "nt":
                self.assertTrue(command.startswith(f'& "{root / ".venv"}'), command)
                self.assertTrue(command.endswith(f'python.exe" "{root / "app" / "rt.py"}"'), command)
                self.assertEqual(f"в PowerShell: `{command} approve`", buildinfo.program_hint("rt.py", "approve", root))
            else:
                import shlex
                self.assertEqual(shlex.split(command), [str(root / ".venv/bin/python"), str(root / "app/rt.py")])
                self.assertEqual(f"в терминале: `{command} approve`", buildinfo.program_hint("rt.py", "approve", root))


class StaleFilesTests(unittest.TestCase):
    """Update removes only what the previous build-info.json proves was ours and unchanged."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "source"
        self.target = Path(self.tmp.name) / "target"
        for name, text in (("server.py", 'VERSION = "2099.1.1.1"\n'), ("old_mod.py", "# old\n"),
                           ("cards.html", "page"), ("tools/check.py", "# check\n"),
                           ("tools/gone.py", "# gone\n"), ("tests/test_old.py", "# old test\n"),
                           ("tests/sub/nested_old.py", "# nested\n"), ("tests/test_keep.py", "# keep\n"),
                           ("docs/model-download-certificate.md", "doc\n")):
            self.write(self.source, name, text)
        shutil.copytree(self.source, self.target)
        buildinfo.write_manifest(self.source, self.target)
        for name in ("old_mod.py", "tools/gone.py", "tests/test_old.py", "tests/sub/nested_old.py"):
            (self.source / name).unlink()
        (self.source / "tests/sub").rmdir()

    @staticmethod
    def write(root, name, text):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def link_dir(self, link, destination):
        """A folder link: a symbolic link, or on Windows a junction (no privilege needed)."""
        try:
            os.symlink(destination, link, target_is_directory=True)
            return
        except (OSError, NotImplementedError):
            pass
        if os.name == "nt":
            done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(destination)],
                                  capture_output=True)
            if done.returncode == 0:
                self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))
                return
        self.skipTest("folder links are not available")

    def report(self):
        return buildinfo.stale_report(self.source, self.target)

    def prune_now(self, what):
        """Delete what the report shows right now (install.ps1 passes the report it printed)."""
        removed, failed, skipped, gone = buildinfo.prune(self.source, self.target, what, self.report())
        self.assertEqual((skipped, gone), ([], []))
        return removed, failed

    def cli(self, *args, stdin=""):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["buildinfo.py", "--source", str(self.source),
                                        "--target", str(self.target), *args]), \
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin if isinstance(stdin, bytes) else stdin.encode("utf-8")))), \
                redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            try:
                buildinfo.main()
                code = 0
            except SystemExit as stop:
                code = stop.code
        return code, stdout.getvalue()

    def test_report_lists_only_files_of_previous_build_missing_from_new_one(self):
        got = self.report()
        self.assertTrue(got["manifest"])
        self.assertEqual(got["stale"], ["old_mod.py", "tests/sub/nested_old.py", "tests/test_old.py",
                                        "tools/gone.py"])
        self.assertEqual((got["modified"], got["unknown"], got["root_unknown"]), ([], [], []))

    def test_report_changes_nothing(self):
        before = sorted(p.relative_to(self.target).as_posix() for p in self.target.rglob("*"))
        self.report()
        self.assertEqual(sorted(p.relative_to(self.target).as_posix() for p in self.target.rglob("*")), before)

    def test_prune_removes_stale_files_and_empty_folders_but_nothing_else(self):
        self.write(self.target, "tools/mine.txt", "mine")
        self.write(self.target, "mine_script.py", "# mine")
        removed, failed = self.prune_now("stale")
        self.assertEqual((sorted(removed), failed), (
            ["old_mod.py", "tests/sub/nested_old.py", "tests/test_old.py", "tools/gone.py"], []))
        self.assertFalse((self.target / "tests/sub").exists())
        for kept in ("tools", "tests", "docs", "tools/mine.txt", "tools/check.py", "tests/test_keep.py",
                     "mine_script.py", "server.py", "cards.html", buildinfo.MANIFEST,
                     "docs/model-download-certificate.md"):
            self.assertTrue((self.target / kept).exists(), kept)
        self.assertEqual(self.prune_now("stale"), ([], []))

    def test_file_changed_after_installation_is_kept_and_reported(self):
        (self.target / "tests/test_old.py").write_text("# the user edited it", encoding="utf-8")
        got = self.report()
        self.assertEqual(got["modified"], ["tests/test_old.py"])
        self.assertNotIn("tests/test_old.py", got["stale"])
        self.prune_now("stale")
        self.assertEqual((self.target / "tests/test_old.py").read_text(encoding="utf-8"), "# the user edited it")

    def test_without_previous_manifest_nothing_is_stale_only_shown(self):
        (self.target / buildinfo.MANIFEST).unlink()
        got = self.report()
        self.assertFalse(got["manifest"])
        self.assertEqual((got["stale"], got["modified"]), ([], []))
        self.assertEqual(got["unknown"], ["tests/sub/nested_old.py", "tests/test_old.py", "tools/gone.py"])
        self.assertEqual(got["root_unknown"], ["old_mod.py"])
        self.assertEqual(self.prune_now("stale"), ([], []))
        self.assertTrue((self.target / "old_mod.py").exists())

    def test_invalid_previous_manifest_is_the_same_as_none(self):
        (self.target / buildinfo.MANIFEST).write_text('{"schema":1,"files":{"old_mod.py":"0"}}', encoding="utf-8")
        got = self.report()
        self.assertFalse(got["manifest"])
        self.assertEqual(got["stale"], [])

    def test_unknown_files_are_user_files_removed_only_by_explicit_prune(self):
        self.write(self.target, "tools/mine.txt", "mine")
        self.write(self.target, "examples/note.txt", "mine")
        self.write(self.target, "tools/__pycache__/check.cpython-312.pyc", "bytecode")
        self.write(self.target, "tools/tools/dup.py", "# nested copy of an old installer")
        self.prune_now("stale")
        got = self.report()
        self.assertEqual(got["unknown"], ["examples/note.txt", "tools/mine.txt"])
        removed, failed = self.prune_now("unknown")
        self.assertEqual((removed, failed), (["examples/note.txt", "tools/mine.txt"], []))
        self.assertTrue((self.target / "tools/check.py").exists())

    def test_prune_unknown_does_not_touch_stale_files(self):
        self.write(self.target, "tools/mine.txt", "mine")
        self.prune_now("unknown")
        self.assertTrue((self.target / "tools/gone.py").exists())
        self.assertTrue((self.target / "old_mod.py").exists())

    def test_unknown_root_file_is_shown_and_never_removed(self):
        self.write(self.target, "mine_script.py", "# mine")
        self.write(self.target, "notes.txt", "not a program file")
        self.assertEqual(self.report()["root_unknown"], ["mine_script.py"])
        for what in ("stale", "unknown"):
            self.prune_now(what)
        self.assertTrue((self.target / "mine_script.py").exists())
        self.assertTrue((self.target / "notes.txt").exists())

    def test_support_folder_missing_from_source_leaves_installed_one_alone(self):
        shutil.rmtree(self.source / "tests")
        got = self.report()
        self.assertFalse([n for n in got["stale"] if n.startswith("tests/")])
        self.prune_now("stale")
        self.assertTrue((self.target / "tests/test_old.py").exists())
        self.assertFalse((self.target / "tools/gone.py").exists())

    def test_manifest_names_outside_program_folder_are_never_touched(self):
        victim = Path(self.tmp.name) / "victim.py"
        victim.write_text("outside", encoding="utf-8")
        for bad in ("../victim.py", "tools/../../victim.py", "/victim.py", "C:/victim.py", "tools\\x.py",
                    "docs/sub/x.md", "other/x.py", "config.json", "tools//x.py", "tools/./x.py"):
            self.assertIsNone(buildinfo.checked_delivery_path(self.target, bad), bad)
        data = json.loads((self.target / buildinfo.MANIFEST).read_text(encoding="utf-8"))
        for bad in ("../victim.py", "config.json", "voices.json"):
            data["files"][bad] = buildinfo.file_hash(victim)
        data["payload_sha256"] = buildinfo.payload_hash(data["files"])
        (self.target / buildinfo.MANIFEST).write_text(json.dumps(data), encoding="utf-8")
        (self.target / "config.json").write_text("{}", encoding="utf-8")
        self.report()
        self.prune_now("stale")
        self.assertEqual(victim.read_text(encoding="utf-8"), "outside")
        self.assertTrue((self.target / "config.json").exists())

    def test_link_inside_program_folder_is_not_followed(self):
        outside = Path(self.tmp.name) / "outside"
        self.write(outside, "gone.py", "# gone\n")
        shutil.rmtree(self.target / "tools")
        self.link_dir(self.target / "tools", outside)
        got = self.report()
        self.assertEqual([n for n in got["stale"] + got["modified"] + got["unknown"]
                          if n.startswith("tools/")], [])
        self.prune_now("stale")
        self.prune_now("unknown")
        self.assertEqual((outside / "gone.py").read_text(encoding="utf-8"), "# gone\n")

    def test_linked_file_is_not_removed(self):
        outside = Path(self.tmp.name) / "outside.py"
        outside.write_text("# old\n", encoding="utf-8")
        (self.target / "old_mod.py").unlink()
        try:
            os.symlink(outside, self.target / "old_mod.py")
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available")
        self.assertNotIn("old_mod.py", self.report()["stale"])
        self.prune_now("stale")
        self.assertTrue(outside.exists())
        self.assertTrue((self.target / "old_mod.py").is_symlink())

    def test_target_that_does_not_exist_has_nothing_to_report(self):
        shutil.rmtree(self.target)
        got = self.report()
        self.assertEqual((got["manifest"], got["stale"], got["unknown"], got["root_unknown"]),
                         (False, [], [], []))

    def test_cli_prints_ascii_json_and_prunes_by_heading(self):
        self.write(self.target, "tools/\u0437\u0430\u043c\u0435\u0442\u043a\u0430.txt", "mine")
        code, out = self.cli("--stale-report")
        self.assertEqual(code, 0)
        self.assertTrue(out.isascii())
        self.assertEqual(len(json.loads(out)["unknown"]), 1)
        self.assertEqual(self.cli("--prune", "stale", "--shown-stdin", stdin=json.dumps(self.report()))[0], 0)
        self.assertFalse((self.target / "old_mod.py").exists())
        self.assertEqual(len(list((self.target / "tools").glob("*.txt"))), 1)
        code, out = self.cli("--prune", "unknown", "--shown-stdin", stdin=json.dumps(self.report()))
        self.assertEqual((code, json.loads(out)["failed"]), (0, []))
        self.assertEqual(list((self.target / "tools").glob("*.txt")), [])

    def test_cli_refuses_without_target_and_with_linked_source(self):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["buildinfo.py", "--source", str(self.source), "--stale-report"]), \
                redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:
                buildinfo.main()
        self.assertEqual((stop.exception.code, stdout.getvalue()), (2, ""))
        real = buildinfo._link
        with patch.object(buildinfo, "_link",
                          side_effect=lambda p: (p.name == "cards.html" and p.parent == self.source) or real(p)):
            self.assertEqual(self.cli("--stale-report"), (1, ""))

    def test_case_only_rename_is_not_stale_root_and_tools(self):
        # the previous build shipped Mod.py and tools/Foo.py; the new one ships mod.py and
        # tools/foo.py with the same bytes. On Windows the installed files keep their old names.
        self.write(self.source, "Mod.py", "# mod\n")
        self.write(self.source, "tools/Foo.py", "# foo\n")
        shutil.copy2(self.source / "Mod.py", self.target / "Mod.py")
        shutil.copy2(self.source / "tools/Foo.py", self.target / "tools/Foo.py")
        manifest = self.target / buildinfo.MANIFEST
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for name in ("Mod.py", "tools/Foo.py"):
            data["files"][name] = buildinfo.file_hash(self.target / name)
        data["payload_sha256"] = buildinfo.payload_hash(data["files"])
        manifest.write_text(json.dumps(data), encoding="utf-8")
        (self.source / "Mod.py").rename(self.source / "mod.py")
        (self.source / "tools/Foo.py").rename(self.source / "tools/foo.py")
        got = self.report()
        self.assertNotIn("Mod.py", got["stale"] + got["modified"])
        self.assertNotIn("tools/Foo.py", got["stale"] + got["modified"])
        self.assertEqual(got["stale"], ["old_mod.py", "tests/sub/nested_old.py", "tests/test_old.py",
                                        "tools/gone.py"])
        self.assertNotIn("Mod.py", got["root_unknown"])
        self.assertNotIn("tools/Foo.py", got["unknown"])
        self.prune_now("stale")
        self.prune_now("unknown")
        self.assertTrue((self.target / "Mod.py").exists())
        self.assertTrue((self.target / "tools/Foo.py").exists())

    def test_prune_deletes_only_the_shown_list_and_reports_the_difference(self):
        shown = self.report()
        self.write(self.target, "tools/.hidden", "appeared after the report")
        self.write(self.target, "tools/later.txt", "appeared after the report")
        self.assertEqual(self.report()["unknown"], ["tools/.hidden", "tools/later.txt"])
        removed, failed, skipped, gone = buildinfo.prune(self.source, self.target, "unknown", shown)
        self.assertEqual((removed, failed, skipped, gone), ([], [], ["tools/.hidden", "tools/later.txt"], []))
        self.assertTrue((self.target / "tools/.hidden").exists())
        shown["stale"].append("tests/test_keep.py")  # shown as stale, but it is shipped: never a candidate
        removed, failed, skipped, gone = buildinfo.prune(self.source, self.target, "stale", shown)
        self.assertEqual(sorted(removed), ["old_mod.py", "tests/sub/nested_old.py", "tests/test_old.py",
                                           "tools/gone.py"])
        self.assertEqual((skipped, gone), ([], ["tests/test_keep.py"]))
        self.assertTrue((self.target / "tests/test_keep.py").exists())

    def test_dot_file_shipped_in_the_kit_survives_delete_mode(self):
        # install.ps1: the report is taken before the copy, the kit's dot-file arrives with the copy
        shown = self.report()
        self.write(self.source, "tools/.keep", "shipped")
        shutil.copytree(self.source / "tools", self.target / "tools", dirs_exist_ok=True)
        removed, failed, skipped, gone = buildinfo.prune(self.source, self.target, "unknown", shown)
        self.assertEqual((removed, failed), ([], []))
        self.assertTrue((self.target / "tools/.keep").exists())

    def test_cli_prune_needs_the_shown_list(self):
        self.assertEqual(self.cli("--prune", "stale")[0], 2)
        self.assertEqual(self.cli("--prune", "stale", "--shown-stdin", stdin="not json")[0], 1)
        self.assertEqual(self.cli("--prune", "stale", "--shown-stdin", stdin="[]")[0], 1)
        self.assertTrue((self.target / "old_mod.py").exists())
        code, out = self.cli("--prune", "stale", "--shown-stdin", stdin="{}")
        self.assertEqual((code, json.loads(out)["removed"]), (0, []))
        self.assertTrue((self.target / "old_mod.py").exists())

    def test_report_lists_links_in_the_folders_an_update_writes_to(self):
        self.assertEqual(self.report()["links"], [])
        outside = Path(self.tmp.name) / "outside"
        self.write(outside, "x.py", "# outside\n")
        self.link_dir(self.target / "tools/jn", outside)
        self.link_dir(self.target / "examples", outside)
        links = self.report()["links"]
        self.assertEqual(links, ["examples", "tools/jn"])
        self.assertEqual((outside / "x.py").read_text(encoding="utf-8"), "# outside\n")

    def test_shown_list_with_a_bom_is_read_from_stdin_and_from_a_file(self):
        # Windows PowerShell with code page 65001 puts a BOM at the start of piped input
        shown = json.dumps(self.report()).encode("ascii")
        code, out = self.cli("--prune", "stale", "--shown-stdin", stdin=BOM + shown)
        self.assertEqual((code, len(json.loads(out)["removed"])), (0, 4))
        self.assertFalse((self.target / "old_mod.py").exists())

    def test_shown_list_file_without_stdin(self):
        listing = Path(self.tmp.name) / "shown.json"
        listing.write_bytes(BOM + json.dumps(self.report()).encode("ascii"))
        code, out = self.cli("--prune", "stale", "--shown-file", str(listing))
        self.assertEqual((code, len(json.loads(out)["removed"])), (0, 4))
        listing.write_bytes(b"not json")
        self.assertEqual(self.cli("--prune", "stale", "--shown-file", str(listing))[0], 1)

    def test_stale_file_that_stays_keeps_its_origin_in_the_new_manifest(self):
        self.prune_now("stale")
        # old_mod.py could not be removed (read-only, -KeepStaleFiles, failed copy): put it back
        (self.target / "old_mod.py").write_text("# old\n", encoding="utf-8")
        (self.target / "tools/gone.py").write_text("# the user changed it\n", encoding="utf-8")
        data = buildinfo.write_manifest(self.source, self.target)
        self.assertIn("old_mod.py", data["files"])
        self.assertNotIn("tools/gone.py", data["files"])  # changed: the user's now
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "modified")  # gone.py is extra
        (self.target / "tools/gone.py").unlink()
        self.assertEqual(buildinfo.identity(self.target)["manifest_status"], "matched")
        self.assertEqual(self.report()["stale"], ["old_mod.py"])  # offered for removal again
        self.prune_now("stale")
        self.assertNotIn("old_mod.py", buildinfo.write_manifest(self.source, self.target)["files"])


if __name__ == "__main__":
    unittest.main()
