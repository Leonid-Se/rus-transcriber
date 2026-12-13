"""Удаление и защиты install.ps1 на синтетических папках (нужен PowerShell: powershell.exe или pwsh)."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import buildinfo
import install_layout

ROOT = Path(__file__).resolve().parent.parent
INSTALL_ROOT = buildinfo.installation_root(ROOT)
UNINSTALL_MODULES = ("buildinfo.py", "install_layout.py", "install_database.py", "storage.py", "install_client.py")


def _shell():
    for name in (("powershell",) if os.name == "nt" else ()) + ("pwsh",):
        found = shutil.which(name)
        if found:
            return found
    return None


def _pinned_runtime():
    """The private runtime the tests run on, when the installer itself accepts it (installed copy, owner's sandbox).

    Removal re-checks the private Python with Test-RuntimeOk (versions, SQLite and the runtime-info.json passport
    against runtime-versions.json). The same functions are asked here, so the test is run only on a runtime that
    check passes, and a change of the passport format needs no edit of the test; CI's Python is another build."""
    shell = _shell()
    if os.name != "nt" or not shell:
        return None
    base = Path(sys.base_prefix)
    command = ("$ErrorActionPreference = 'Stop'; Import-Module $env:RT_MODULE; "
               "$spec = Read-RuntimeSpec $env:RT_SPEC; "
               "if (Test-RuntimeOk $env:RT_DIR $spec) { exit 0 } else { exit 3 }")
    env = dict(os.environ, RT_MODULE=str(INSTALL_ROOT / "install-runtime.psm1"),
               RT_SPEC=str(INSTALL_ROOT / "runtime-versions.json"), RT_DIR=str(base))
    try:
        result = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                                stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return base if result.returncode == 0 else None


@unittest.skipUnless(os.name == "nt" and _shell(), "тест установщика рассчитан на Windows и PowerShell")
class InstallUninstallTests(unittest.TestCase):
    def test_uninstall_scenarios_and_git_guards(self):
        result = subprocess.run(
            [_shell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
             str(ROOT / "tests" / "install_uninstall_harness.ps1"), "-Script", str(INSTALL_ROOT / "install.ps1")],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=600)
        tail = (result.stdout + result.stderr)[-4000:]
        self.assertEqual(result.returncode, 0, tail)
        self.assertIn("FAILED: 0", result.stdout, tail)


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell") and _pinned_runtime(),
                     "нужны Windows PowerShell и закреплённая частная среда (есть в установленной копии; в CI её нет)")
class VerifiedRemovalTests(unittest.TestCase):
    """Успешное удаление подтверждённой установки новой раскладки настоящим install.ps1 -Uninstall."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="uninstall-ok-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        source, self.target, self.data = root / "source", root / "program", root / "data"
        source.mkdir()
        self.target.mkdir()
        for name in buildinfo.INSTALL_ROOT_FILES:
            shutil.copyfile(INSTALL_ROOT / name, source / name)
        for name in UNINSTALL_MODULES:
            shutil.copyfile(ROOT / name, source / name)
        (source / "server.py").write_text('VERSION = "2099.1.1.1"\n', encoding="utf-8")
        shutil.copytree(_pinned_runtime(), self.target / "runtime",
                        ignore=shutil.ignore_patterns("__pycache__", "site-packages"))
        for relative in (".venv/Lib/site-packages/mod.py", "cache/pip/wheel.bin"):
            (self.target / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.target / relative).write_text("synthetic environment", encoding="utf-8")
        buildinfo.stage_application(source, self.target)
        install_layout.publish_installation(source, self.target, self.data)
        self.recording = self.data / "audio.wav"
        self.recording.write_bytes(b"synthetic audio")
        self.user_file = self.target / "app" / "notes.txt"
        self.user_file.write_text("user", encoding="utf-8")
        self.changed = self.target / "app" / "server.py"
        self.changed.write_text("# edited by the user\n", encoding="utf-8")
        (self.target / "runtime" / "Lib" / "user.txt").write_text("user", encoding="utf-8")
        # Environment files are the installer's own: they go by the inventory even when changed.
        (self.target / ".venv" / "Lib" / "site-packages" / "mod.py").write_text("changed", encoding="utf-8")
        # What the server and the environment leave beside the inventory: bytecode and empty folders.
        (self.target / "app" / "__pycache__").mkdir()
        (self.target / "app" / "__pycache__" / "server.cpython-313.pyc").write_bytes(b"bytecode")
        (self.target / ".venv" / "Include").mkdir()

    def data_hashes(self):
        return {path.relative_to(self.data).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(self.data.rglob("*")) if path.is_file()}

    def program_tree(self):
        return sorted(path.relative_to(self.target).as_posix() for path in self.target.rglob("*") if path.is_file())

    def uninstall(self, script=None, *extra):
        script = script or INSTALL_ROOT / "install.ps1"
        target = "" if script.parent == self.target else f" -Target '{self.target}' -DataDir '{self.data}'"
        env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
        # UTF-8 output: the refusals are checked by their text, whatever the console code page.
        command = ("[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
                   f"& '{script}' -Uninstall{target} -SkipClaudeConfig {' '.join(extra)}; exit $LASTEXITCODE")
        return subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=300, env=env)

    def test_refusals_change_nothing_then_an_interrupted_removal_is_completed(self):
        data, tree = self.data_hashes(), self.program_tree()
        result = self.uninstall()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Для подтверждённого удаления без терминала укажите -Yes.", result.stdout + result.stderr)
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", str(self.target)])
        try:
            result = self.uninstall(None, "-Yes")
        finally:
            sleeper.kill()
            sleeper.wait()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Закройте программу перед удалением.", result.stdout + result.stderr)
        (self.target / ".git").mkdir()
        result = self.uninstall(None, "-Yes")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Цель находится в рабочей копии Git.", result.stdout + result.stderr)
        (self.target / ".git").rmdir()
        self.assertEqual((self.program_tree(), self.data_hashes()), (tree, data))

        # A file held open stops the removal midway; the record lets the next run (from the program folder) finish.
        held = (self.target / "app" / "storage.py").open("rb")
        try:
            result = self.uninstall(None, "-Yes")
        finally:
            held.close()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue((self.target / buildinfo.INSTALL_OPERATION).is_file())
        result = self.uninstall(self.target / "install.ps1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("удалено файлов:", result.stdout)

        self.assertEqual(self.data_hashes(), data)
        self.assertEqual(self.recording.read_bytes(), b"synthetic audio")
        self.assertEqual(self.user_file.read_text(encoding="utf-8"), "user")
        self.assertEqual(self.changed.read_text(encoding="utf-8"), "# edited by the user\n")
        left = self.program_tree()
        for gone in (buildinfo.MANIFEST, buildinfo.INSTALL_OPERATION, install_layout.ENVIRONMENT_INVENTORY,
                     "install.ps1", "app/buildinfo.py", "runtime/python.exe", ".venv/Lib/site-packages/mod.py",
                     "cache/pip/wheel.bin"):
            self.assertNotIn(gone, left)
        self.assertEqual(sorted(left), ["app/notes.txt", "app/server.py", "runtime/Lib/user.txt"])
        # Bytecode, the installer's runtime-info.json and emptied folders go; folders with kept files stay.
        self.assertEqual(sorted(path.relative_to(self.target).as_posix() for path in self.target.rglob("*")),
                         ["app", "app/notes.txt", "app/server.py", "runtime", "runtime/Lib", "runtime/Lib/user.txt"])


if __name__ == "__main__":
    unittest.main()
