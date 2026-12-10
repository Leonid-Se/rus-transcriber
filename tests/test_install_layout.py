"""Публикация, повтор, удаление и настройки Claude в синтетических папках."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import buildinfo
import install_client
import install_layout
import storage


class InstallerLayoutTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="layout-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.target = self.root / "program"
        self.data = self.root / "data"
        self.source.mkdir()
        self.target.mkdir()
        for name in (*buildinfo.INSTALL_ROOT_FILES, "buildinfo.py", "server.py"):
            (self.source / name).write_text('VERSION = "2099.1.1.1"\n', encoding="utf-8")

    def install(self):
        buildinfo.stage_application(self.source, self.target)
        return install_layout.publish_installation(self.source, self.target, self.data)

    def test_install_creates_empty_v5_and_removal_plan_excludes_data_and_changed_files(self):
        first = self.install()
        self.assertEqual(first["layout"], 1)
        db = self.data / "state.sqlite3"
        self.assertEqual(set(self.data.iterdir()), {db})
        store = storage.open_snapshot_readonly(db)
        try:
            self.assertEqual(store.current_identity()["display_name"], "")
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM recordings").fetchone()[0], 0)
        finally:
            store.close()
        changed = self.target / "app/buildinfo.py"
        changed.write_text("# user edited", encoding="utf-8")
        unknown = self.target / "hf.txt"
        unknown.write_text("synthetic", encoding="utf-8")
        before = db.read_bytes()
        plan = install_layout.uninstall_report(self.target, self.data)
        # the report lists recorded files; install.ps1 compares each with its hash before deleting it
        self.assertEqual(plan["files"]["app/buildinfo.py"], buildinfo.file_hash(self.source / "buildinfo.py"))
        self.assertNotIn("hf.txt", plan["files"])
        self.assertIn("app/server.py", plan["files"])
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(changed.read_text(encoding="utf-8"), "# user edited")
        self.assertEqual(unknown.read_text(encoding="utf-8"), "synthetic")
        self.assertTrue((self.target / "app/server.py").exists())

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell removal")
    def test_powershell_removes_only_approved_files_and_owned_environment(self):
        for path in (self.target / "runtime/base.bin", buildinfo.venv_python(self.target).with_name("launcher.bin"),
                     self.target / "cache/runtime-dl/download.bin"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic environment")
        self.install()
        report = install_layout.uninstall_report(self.target, self.data)
        self.assertIn("runtime/base.bin", report["files"])
        self.assertIn("cache/runtime-dl/download.bin", report["files"])
        previous = self.target / "runtime/notes.txt"
        previous.write_text("keep", encoding="utf-8")
        modified = self.target / "app/buildinfo.py"
        modified.write_text("# user edited after seeing the report", encoding="utf-8")
        operation = self.target / "install-operation.json"
        record = {"schema": 1, "action": "uninstall", "target_dir": str(self.target), "data_dir": str(self.data),
                  "files": report["files"], "manifest_sha256": report["manifest_sha256"]}
        operation.write_text(json.dumps(record), encoding="utf-8")
        repo = buildinfo.installation_root(Path(__file__).resolve().parents[1])
        script = r"""
$ErrorActionPreference = 'Stop'
$root = $env:RT_TEST_REPO
$Target = $env:RT_TEST_TARGET
$passportPath = Join-Path $Target 'build-info.json'
$operationPath = Join-Path $Target 'install-operation.json'
Import-Module (Join-Path $root 'install-runtime.psm1')
$tokens = $null
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile((Join-Path $root 'install.ps1'), [ref]$tokens, [ref]$errors)
foreach ($func in $ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]}, $true)) {
    if ($func.Name -in @('Get-InstallFileHash','Write-InstallOperation','Remove-EmptyInstallFolders','Complete-VerifiedRemoval','Remove-VerifiedInstallation')) {
        . ([scriptblock]::Create($func.Extent.Text))
    }
}
$record = Get-Content -LiteralPath $operationPath -Raw -Encoding UTF8 | ConvertFrom-Json
Remove-VerifiedInstallation $record
"""
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            env=dict(os.environ, RT_TEST_REPO=str(repo), RT_TEST_TARGET=str(self.target)),
            capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode(errors="replace"))
        self.assertTrue((self.data / "state.sqlite3").is_file())
        self.assertEqual(modified.read_text(encoding="utf-8"), "# user edited after seeing the report")
        self.assertEqual(previous.read_text(encoding="utf-8"), "keep")
        self.assertFalse(operation.exists())
        self.assertFalse((self.target / "cache/runtime-dl/download.bin").exists())
        self.assertFalse((self.target / ".venv").exists())
        self.assertFalse((self.target / "runtime/base.bin").exists())

    def reserve(self, name, *, extra=None):
        folder = self.target / name
        files = {}
        for relative, text in ((".venv/Lib/site-packages/mod.py", "pkg"), ("runtime/python.exe", "py")):
            path = folder.joinpath(*relative.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            files[relative] = buildinfo.file_hash(path)
        (folder / "runtime/runtime-info.json").write_text(json.dumps({"by": "install.ps1"}), encoding="utf-8")
        (folder / install_layout.ENVIRONMENT_INVENTORY).write_text(
            json.dumps({"schema": 1, "files": files}), encoding="utf-8")
        if extra:
            (folder / extra).parent.mkdir(parents=True, exist_ok=True)
            (folder / extra).write_text("user", encoding="utf-8")
        return folder

    def test_next_successful_update_retires_older_environment_reserves_by_inventory(self):
        self.install()
        old = self.reserve("environment.previous-" + "a" * 32)
        changed = self.reserve("environment.previous-" + "b" * 32, extra=".venv/notes.txt")
        current = self.reserve("environment.previous-" + "c" * 32)
        foreign = self.target / "environment.previous-other"
        foreign.mkdir()
        self.assertEqual(install_layout.retire_reserved_environments(self.target, keep=current.name),
                         [str(changed)])
        self.assertFalse(old.exists())
        # the unknown file and the inventory that explains the reserve stay
        self.assertEqual(sorted(p.relative_to(changed).as_posix() for p in changed.rglob("*") if p.is_file()),
                         [".venv/notes.txt", install_layout.ENVIRONMENT_INVENTORY])
        self.assertTrue((current / "runtime/python.exe").is_file())
        self.assertTrue(foreign.is_dir())
        (self.source / "server.py").write_text('VERSION = "2099.1.1.2"\n', encoding="utf-8")
        summary = self.install()
        self.assertEqual(summary["kept_previous_environments"], [str(changed)])
        self.assertFalse(current.exists())

    def test_update_preserves_existing_database_and_refuses_a_different_data_dir(self):
        self.install()
        db = self.data / "state.sqlite3"
        before = db.read_bytes()
        (self.source / "server.py").write_text('VERSION = "2099.1.1.2"', encoding="utf-8")
        buildinfo.stage_application(self.source, self.target)
        with self.assertRaisesRegex(ValueError, "отличается"):
            install_layout.publish_installation(self.source, self.target, self.root / "different-data")
        install_layout.publish_installation(self.source, self.target, self.data)
        self.assertEqual(db.read_bytes(), before)
        self.assertFalse((self.target / "app.old").exists())

    def test_update_preserves_changed_obsolete_files_and_keeps_stale_when_requested(self):
        for name in ("obsolete.py", "changed.py"):
            (self.source / name).write_bytes(b"# previous delivery")
        self.install()
        for name in ("obsolete.py", "changed.py"):
            (self.source / name).unlink()
        changed = self.target / "app/changed.py"
        changed.write_bytes(b"# user edit")
        # S349-2: bytecode the server wrote beside the code is neither a user file nor stale
        bytecode = self.target / "app/__pycache__/server.cpython-313.pyc"
        bytecode.parent.mkdir()
        bytecode.write_bytes(b"bytecode")
        plan = install_layout.check_installed_application(self.source, self.target, self.data)
        self.assertIn("obsolete.py", plan["stale"])
        self.assertIn("changed.py", plan["preserved"])
        self.assertFalse([name for name in plan["stale"] + plan["preserved"] if "__pycache__" in name], plan)
        buildinfo.stage_application(self.source, self.target)
        install_layout.publish_installation(self.source, self.target, self.data, keep_stale=True)
        self.assertEqual(changed.read_bytes(), b"# user edit")
        self.assertEqual((self.target / "app/obsolete.py").read_bytes(), b"# previous delivery")
        self.assertFalse(bytecode.parent.exists())
        # the originals of the copied user files do not pile up next to app
        self.assertEqual(sorted(p.name for p in self.target.iterdir() if p.name.startswith("app")), ["app"])

    def test_retry_of_a_switch_from_a_changed_delivery_stops_with_its_own_error(self):
        """S349-3: after the switch record, a retry from another delivery (git pull in the same clone) stops."""
        buildinfo.stage_application(self.source, self.target)
        with patch.object(install_layout, "publish_root_files", side_effect=PermissionError("blocked")):
            with self.assertRaises(PermissionError):
                install_layout.publish_installation(self.source, self.target, self.data)
        (self.source / "server.py").write_text('VERSION = "2099.1.1.9"', encoding="utf-8")
        with self.assertRaises(buildinfo.DeliveryChanged):
            install_layout.publish_installation(self.source, self.target, self.data)
        self.assertTrue((self.target / buildinfo.INSTALL_OPERATION).is_file())

    def test_resumes_after_database_creation_with_the_same_database(self):
        buildinfo.stage_application(self.source, self.target)
        with patch.object(install_layout, "publish_root_files", side_effect=PermissionError("blocked")):
            with self.assertRaises(PermissionError):
                install_layout.publish_installation(self.source, self.target, self.data)
        db = self.data / "state.sqlite3"
        before = db.read_bytes()
        self.assertTrue((self.target / buildinfo.INSTALL_OPERATION).is_file())
        self.assertFalse((self.target / buildinfo.MANIFEST).exists())
        install_layout.publish_installation(self.source, self.target, self.data)
        self.assertEqual(db.read_bytes(), before)
        self.assertFalse((self.target / buildinfo.INSTALL_OPERATION).exists())

    def test_break_around_database_creation_is_completed_by_a_retry(self):
        """T349-5: a break after the database appeared (or while it was unpublished) but before its hash."""
        real = install_layout.create_store
        for published in (True, False):
            with self.subTest(published=published):
                for path in (self.target, self.data):
                    for item in sorted(path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                        item.rmdir() if item.is_dir() else item.unlink()
                self.data.rmdir() if self.data.exists() else None

                def broken(data):
                    if published:
                        real(data)
                    else:
                        data.mkdir(parents=True, exist_ok=True)
                        (data / ("state.sqlite3.incomplete-" + "0" * 32)).write_bytes(b"partial")
                    raise PermissionError("power off")

                buildinfo.stage_application(self.source, self.target)
                with patch.object(install_layout, "create_store", side_effect=broken):
                    with self.assertRaises(PermissionError):
                        install_layout.publish_installation(self.source, self.target, self.data)
                before = (self.data / "state.sqlite3").read_bytes() if published else None
                install_layout.publish_installation(self.source, self.target, self.data)
                self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["state.sqlite3"])
                if published:
                    self.assertEqual((self.data / "state.sqlite3").read_bytes(), before)
                self.assertFalse((self.target / buildinfo.INSTALL_OPERATION).exists())

    def test_break_before_the_environment_inventory_appears_is_completed_by_a_retry(self):
        """T349-5: the inventory hash is in the journal, the file itself not yet."""
        for relative in ("runtime/python.exe", ".venv/Scripts/python.exe"):
            (self.target / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.target / relative).write_text("synthetic", encoding="utf-8")
        buildinfo.stage_application(self.source, self.target)
        with patch.object(install_layout.os, "link", side_effect=PermissionError("power off")):
            with self.assertRaises(PermissionError):
                install_layout.publish_installation(self.source, self.target, self.data)
        inventory = self.target / install_layout.ENVIRONMENT_INVENTORY
        self.assertFalse(inventory.exists())
        summary = install_layout.publish_installation(self.source, self.target, self.data)
        self.assertEqual(summary["environment_inventory_sha256"], buildinfo.file_hash(inventory))
        self.assertEqual([p.name for p in self.target.iterdir() if p.name.endswith(".tmp")], [])
        self.assertIn("runtime/python.exe", install_layout.uninstall_report(self.target, self.data)["files"])

    SITE = ".venv/Lib/site-packages/"
    RECORD = SITE + "synthetic-1.0.dist-info/RECORD"
    PRUNED = (SITE + "pandas/tests/frame/test_a.py", SITE + "pandas/tests/__pycache__/x.pyc",
              SITE + "onnx/backend/test/data/node/model.pb", SITE + "torch/include/c10/core.h",
              SITE + "openvino/include/oneapi/tbb.h", SITE + "torch/lib/torch_cpu.lib", "cache/pip/http-v2/a/b")
    KEPT = (SITE + "pandas/core/frame.py", SITE + "jinja2/tests.py", SITE + "torch/testing/_comparison.py",
            SITE + "onnx/backend/test/loader/__init__.py", SITE + "torch/lib/torch_cpu.dll",
            SITE + "torch/lib/include.lib/keep.txt", "runtime/Lib/test/test_x.py", "runtime/include/Python.h",
            "cache/runtime-dl/python.nupkg", ".venv/Scripts/python.exe", "runtime/python.exe", RECORD)

    def environment(self, names, *, by_pip=True):
        """Synthetic files; those in site-packages enter the RECORD of one package unless by_pip is false."""
        record = self.target.joinpath(*self.RECORD.split("/"))
        for relative in names:
            path = self.target.joinpath(*relative.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            if relative != self.RECORD:
                path.write_text("synthetic", encoding="utf-8")
            if by_pip and relative.startswith(self.SITE):
                record.parent.mkdir(parents=True, exist_ok=True)
                with record.open("a", encoding="utf-8", newline="") as rows:
                    rows.write(relative[len(self.SITE):] + ",,\n")

    def inventory_files(self):
        inventory = self.target / install_layout.ENVIRONMENT_INVENTORY
        return sorted(json.loads(inventory.read_text(encoding="utf-8"))["files"])

    def test_inventory_leaves_out_what_the_program_never_reads(self):
        self.environment(self.PRUNED + self.KEPT)
        own = (self.SITE + "pandas/tests/notes.txt", self.SITE + "torch/include/local.h", self.SITE + "pkg/tests/a.py")
        self.environment(own, by_pip=False)
        summary = self.install()
        inventory = self.target / install_layout.ENVIRONMENT_INVENTORY
        self.assertEqual(summary["environment_inventory_sha256"], buildinfo.file_hash(inventory))
        self.assertEqual(self.inventory_files(), sorted(self.KEPT + own))
        for relative in self.PRUNED:
            self.assertFalse(self.target.joinpath(*relative.split("/")).exists(), relative)
        for folder in ("pandas/tests/frame", "openvino/include", "onnx/backend/test/data"):
            self.assertFalse((self.target / self.SITE / folder).exists(), folder)
        self.assertFalse((self.target / "cache/pip").exists())
        self.assertTrue((self.target / self.SITE / "onnx/backend/test/loader").is_dir())

    def test_an_unreadable_record_keeps_the_files_of_its_package(self):
        self.environment(self.PRUNED + self.KEPT)
        self.target.joinpath(*self.RECORD.split("/")).write_bytes(b"\xff\xfe not utf-8")
        self.install()
        self.assertEqual(self.inventory_files(), sorted(self.KEPT + self.PRUNED[:-1]))

    def link_outside(self):
        outside = self.root / "outside"
        (outside / "tests").mkdir(parents=True)
        (outside / "tests/user.txt").write_text("user", encoding="utf-8")
        link = self.target / self.SITE / "zzz_last_package"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
            self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        return outside

    def test_a_link_anywhere_in_the_environment_stops_before_any_removal(self):
        self.environment(self.PRUNED + self.KEPT)
        outside = self.link_outside()
        buildinfo.stage_application(self.source, self.target)
        with self.assertRaisesRegex(ValueError, "ссылка"):
            install_layout.publish_installation(self.source, self.target, self.data)
        for relative in self.PRUNED + self.KEPT:
            self.assertTrue(self.target.joinpath(*relative.split("/")).exists(), relative)
        self.assertEqual((outside / "tests/user.txt").read_text(encoding="utf-8"), "user")
        self.assertFalse((self.target / install_layout.ENVIRONMENT_INVENTORY).exists())

    def break_after_the_inventory(self, step):
        buildinfo.stage_application(self.source, self.target)
        with patch.object(install_layout, step, side_effect=PermissionError("power off")):
            with self.assertRaises(PermissionError):
                install_layout.publish_installation(self.source, self.target, self.data)
        inventory = self.target / install_layout.ENVIRONMENT_INVENTORY
        self.assertTrue(inventory.is_file())
        return inventory

    def test_a_retry_after_the_inventory_walks_the_environment_again(self):
        """TIS-1: pip runs again on a retry; the inventory written before the break is replaced, also after the
        new passport (break before the journal is closed)."""
        for step in ("publish_root_files", "retire_previous_application"):
            with self.subTest(step=step):
                self.setUp()
                self.environment(self.KEPT)
                inventory = self.break_after_the_inventory(step)
                added = (self.SITE + "pip/new.py", self.SITE + "pkg/tests/test_new.py", "cache/pip/http-v2/c")
                self.environment(added)
                summary = install_layout.publish_installation(self.source, self.target, self.data)
                self.assertEqual(self.inventory_files(), sorted(self.KEPT + (self.SITE + "pip/new.py",)))
                self.assertEqual(summary["environment_inventory_sha256"], buildinfo.file_hash(inventory))
                self.assertEqual(buildinfo.read_install_manifest(self.target)["environment_inventory_sha256"],
                                 buildinfo.file_hash(inventory))
                self.assertFalse((self.target / self.SITE / "pkg/tests").exists())
                self.assertFalse((self.target / buildinfo.INSTALL_OPERATION).exists())

    def test_a_link_found_on_a_retry_keeps_the_previous_inventory(self):
        """T365-1: the previous inventory goes only after the whole environment is walked."""
        self.environment(self.KEPT + self.PRUNED[:1])
        inventory = self.break_after_the_inventory("publish_root_files")
        before = inventory.read_bytes()
        self.environment(self.PRUNED[1:2])
        self.link_outside()
        with self.assertRaisesRegex(ValueError, "ссылка"):
            install_layout.publish_installation(self.source, self.target, self.data)
        self.assertEqual(inventory.read_bytes(), before)
        self.assertTrue(self.target.joinpath(*self.PRUNED[1].split("/")).exists())

    def test_inventory_without_a_journal_hash_stays_foreign(self):
        for relative in ("runtime/python.exe", ".venv/Scripts/python.exe"):
            (self.target / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.target / relative).write_text("synthetic", encoding="utf-8")
        inventory = self.target / install_layout.ENVIRONMENT_INVENTORY
        inventory.write_text("{}", encoding="utf-8")
        journal = self.target / buildinfo.INSTALL_OPERATION
        journal.write_text("{}", encoding="utf-8")
        for record in ({}, {"environment_inventory_sha256": "0" * 64}):
            with self.assertRaisesRegex(ValueError, "не подтверждён"):
                install_layout._record_environment(self.target, record, journal)
        self.assertEqual(inventory.read_text(encoding="utf-8"), "{}")

    def test_break_after_the_new_passport_still_retires_app_old(self):
        """T349-6: app.old is retired by the journal, so a retry after the passport leaves no app.old."""
        self.install()
        (self.source / "server.py").write_text('VERSION = "2099.1.1.2"\n', encoding="utf-8")
        buildinfo.stage_application(self.source, self.target)
        with patch.object(install_layout, "retire_previous_application", side_effect=PermissionError("power off")):
            with self.assertRaises(PermissionError):
                install_layout.publish_installation(self.source, self.target, self.data)
        self.assertTrue((self.target / "app.old").is_dir())
        install_layout.publish_installation(self.source, self.target, self.data)
        self.assertFalse((self.target / "app.old").exists())
        self.assertFalse((self.target / buildinfo.INSTALL_OPERATION).exists())
        (self.source / "server.py").write_text('VERSION = "2099.1.1.3"\n', encoding="utf-8")
        self.install()
        self.assertIn("2099.1.1.3", (self.target / "app/server.py").read_text(encoding="utf-8"))

    def test_refuses_occupied_data_and_never_opens_unknown_target_for_uninstall(self):
        self.data.mkdir()
        note = self.data / "reserved.json"
        note.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Папка данных занята"):
            self.install()
        with self.assertRaisesRegex(ValueError, "паспорт"):
            install_layout.uninstall_report(self.target, self.data)
        self.assertEqual(note.read_text(encoding="utf-8"), "keep")
        self.assertFalse((self.target / "app").exists())


class ClaudeConnectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="claude-layout-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "claude.json"
        self.data = self.root / "data"
        self.target = self.root / "program"

    def test_existing_connection_backup_contains_only_reconstructable_fields(self):
        old_target = self.root / "old"
        command = str(buildinfo.venv_python(old_target))
        args = [str(old_target / "app" / "server.py")]
        original = {"theme": {"width": 10000000000000001}, "mcpServers": {
            "other": {"command": "other", "env": {"TOKEN": "synthetic-other"}},
            "rus-transcriber": {"command": command, "args": args,
                                "env": {"HF_TOKEN": "synthetic-token", "OTHER": "synthetic-secret"}},
        }}
        self.path.write_text(json.dumps(original), encoding="utf-8-sig")
        before = self.path.read_bytes()
        with self.assertRaises(install_client.OtherInstallation):
            install_client.change_connection(self.path, self.target, self.data)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.data.exists())
        self.assertTrue(install_client.change_connection(self.path, self.target, self.data, replace_other=True))
        updated = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(updated["theme"], original["theme"])
        self.assertEqual(updated["mcpServers"]["other"], original["mcpServers"]["other"])
        env = updated["mcpServers"]["rus-transcriber"]["env"]
        if os.name == "nt":
            self.assertEqual(env["HF_TOKEN"], install_client.TOKEN_PLACEHOLDER)
        else:
            self.assertNotIn("HF_TOKEN", env)
        backup, = (self.data / "backups/install").iterdir()
        saved = json.loads(backup.read_text(encoding="utf-8"))
        self.assertEqual(saved["rus-transcriber"], {"command": command, "args": args})
        self.assertEqual(Path(saved["config"]), self.path)
        self.assertIn("created_at", saved)
        self.assertFalse(install_client.change_connection(self.path, self.target, self.data))
        self.assertEqual(list(backup.parent.iterdir()), [backup])
        self.assertFalse(install_client.change_connection(self.path, old_target, self.data, remove=True))
        self.assertTrue(install_client.change_connection(self.path, self.target, self.data, remove=True))

    def test_same_installation_keeps_the_saved_token(self):
        command = str(buildinfo.venv_python(self.target))
        server = str(self.target / "app/server.py")
        self.path.write_text(json.dumps({"mcpServers": {"rus-transcriber": {
            "command": command, "args": [server], "env": {"HF_TOKEN": "synthetic-token"},
        }}}), encoding="utf-8")
        self.assertTrue(install_client.change_connection(self.path, self.target, self.data))
        active = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(active["mcpServers"]["rus-transcriber"]["env"]["HF_TOKEN"], "synthetic-token")

    def test_refuses_to_change_another_setting_with_a_high_precision_number(self):
        raw = b'{"a": 0.12345678901234567890123456789, "mcpServers": {}}'
        self.path.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "изменение других настроек"):
            install_client.change_connection(self.path, self.target, self.data)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertFalse(self.data.exists())
