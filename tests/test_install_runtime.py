"""Частный Python 3.13 и SQLite 3.54.1 в install.ps1: проверка, сборка и обновление runtime (нужен PowerShell и Windows).

Сеть не используется: пакет Python и архив SQLite делаются из Python этого компьютера и «скачиваются» по file://."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import buildinfo

ROOT = Path(__file__).resolve().parent.parent
BASE = Path(sys.base_prefix)
# Что не нужно для работы Python из пакета и только удлиняет тест
SKIP_DIRS = {"site-packages", "test", "tests", "idlelib", "turtledemo", "__pycache__", "lib2to3",
             "tkinter", "pydoc_data", "distutils"}


def _shell():
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _spec_values():
    manifest = json.loads((buildinfo.installation_root(ROOT) / "runtime-versions.json").read_text(encoding="utf-8"))
    components = {component["name"]: component for component in manifest["components"]}
    python = components["python"]
    sqlite = components["sqlite"]
    return {
        "PythonVersion": python["version"],
        "PythonUrl": python["url"],
        "PythonSha512": python["hashes"]["sha512"],
        "SqliteVersion": sqlite["version"],
        "SqliteUrl": sqlite["url"],
        "SqliteZipSha256": sqlite["hashes"]["sha256"],
        "SqliteZipSha3": sqlite["hashes"]["sha3_256"],
        "SqliteDllSha256": manifest["sqlite_dll"]["sha256"],
    }


def _layout_ok():
    return (os.name == "nt" and (BASE / "python.exe").is_file() and (BASE / "DLLs" / "sqlite3.dll").is_file()
            and (BASE / "Lib" / "os.py").is_file())


def _hash(path, algo):
    h = hashlib.new(algo)
    h.update(Path(path).read_bytes())
    return h.hexdigest()


def make_fixtures(folder):
    """Копия Python этого компьютера как «пакет с tools/» и архив с его sqlite3.dll + таблица со всеми хэшами."""
    folder = Path(folder)
    nupkg = folder / "python.fixture.nupkg"
    with zipfile.ZipFile(nupkg, "w", zipfile.ZIP_STORED) as z:
        z.writestr("python.nuspec", "<package/>")
        for name in ("python.exe", "pythonw.exe"):
            if (BASE / name).is_file():
                z.write(BASE / name, "tools/" + name)
        for pattern in ("python*.dll", "vcruntime*.dll", "LICENSE.txt"):
            for f in BASE.glob(pattern):
                z.write(f, "tools/" + f.name)
        for top in ("DLLs", "Lib"):
            for dirpath, dirnames, filenames in os.walk(BASE / top):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for fn in filenames:
                    if fn.endswith("-orig"):  # у частного runtime рядом с sqlite3.dll лежит её исходная копия (её создаёт сборка)
                        continue
                    f = Path(dirpath) / fn
                    z.write(f, "tools/" + f.relative_to(BASE).as_posix())
    sqlite_zip = folder / "sqlite-fixture.zip"
    dll = BASE / "DLLs" / "sqlite3.dll"
    with zipfile.ZipFile(sqlite_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(dll, "sqlite3.dll")
        z.writestr("sqlite3.def", "EXPORTS\n")
    import sqlite3
    spec = {
        "python_exe": str(BASE / "python.exe"),
        "python_version": "%d.%d.%d" % sys.version_info[:3],
        "python_url": nupkg.as_uri(), "python_sha512": _hash(nupkg, "sha512"),
        "sqlite_version": sqlite3.sqlite_version,
        "sqlite_url": sqlite_zip.as_uri(), "sqlite_zip_sha256": _hash(sqlite_zip, "sha256"),
        "sqlite_zip_sha3": _hash(sqlite_zip, "sha3_256"), "sqlite_dll_sha256": _hash(dll, "sha256"),
    }
    (folder / "spec.json").write_text(json.dumps(spec), encoding="utf-8")


@unittest.skipUnless(_shell() and _layout_ok(), "нужны Windows, PowerShell и обычная установка Python с DLLs/sqlite3.dll")
class InstallRuntimeHarnessTests(unittest.TestCase):
    def test_runtime_helpers_and_install_modes(self):
        with tempfile.TemporaryDirectory(prefix="rt-fix-") as fx:
            make_fixtures(fx)
            # PSModulePath от родительского pwsh 7 (шаги GitHub Actions) лишает Windows PowerShell 5.1 встроенных
            # модулей (Get-FileHash и др.): запускаем с обычным путём модулей, как у человека
            env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
            result = subprocess.run(
                [_shell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                 str(ROOT / "tests" / "install_runtime_harness.ps1"), "-Script", str(buildinfo.installation_root(ROOT) / "install.ps1"),
                 "-Fixtures", fx],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=900, env=env)
        tail = (result.stdout + result.stderr)[-6000:]
        self.assertEqual(result.returncode, 0, tail)
        self.assertIn("FAILED: 0", result.stdout, tail)


class PinnedValuesTests(unittest.TestCase):
    """Закреплённые хэши и версии совпадают в install.ps1, документе о сторонних компонентах и CI."""

    def setUp(self):
        self.spec = _spec_values()

    def read_repo_file(self, name):
        path = ROOT / name
        if not (ROOT / ".git").exists():
            # Установленная копия: файл мог остаться от прежних установок (папка была рабочей копией) и не
            # обновляться; сверять его с новыми значениями можно, только если он входит в поставку (build-info.json)
            try:
                shipped = set(json.loads((buildinfo.installation_root(ROOT) / "build-info.json").read_text(encoding="utf-8"))["files"])
            except (OSError, ValueError, KeyError, TypeError):
                shipped = set()
            if name not in shipped or not path.exists():
                self.skipTest(f"{name} не входит в комплект установки")
        return path.read_text(encoding="utf-8")

    def test_table_has_all_keys(self):
        for key in ("PythonVersion", "PythonUrl", "PythonSha512", "SqliteVersion", "SqliteUrl", "SqliteZipSha256",
                    "SqliteZipSha3", "SqliteDllSha256"):
            self.assertIn(key, self.spec)

    def test_notices_repeat_the_pins(self):
        notices = self.read_repo_file("THIRD_PARTY_NOTICES.md")
        for key in ("PythonVersion", "PythonSha512", "SqliteVersion", "SqliteZipSha256", "SqliteZipSha3", "SqliteDllSha256"):
            self.assertIn(self.spec[key], notices, key)

    def test_ci_reads_the_shared_runtime_spec_and_checks_cached_venv(self):
        workflow = self.read_repo_file(".github/workflows/tests.yml")
        windows = workflow[workflow.index("name: Restore test dependencies"):workflow.index("name: Prepare isolated Windows test directories")]
        self.assertIn("Import-Module ./install-runtime.psm1", windows)
        self.assertIn("Read-RuntimeSpec ./runtime-versions.json", windows)
        self.assertIn("hashFiles('.github/workflows/tests.yml', 'runtime-versions.json', 'install-runtime.psm1')", windows)
        self.assertIn("Get-VenvState $venv $runtime", windows)
        self.assertIn("Test-RuntimeOk $runtime $spec $venvPython", windows)

    def test_development_docs_describe_the_runtime_report(self):
        doc = self.read_repo_file("docs/development-and-installation.md")
        for phrase in ("runtime-info.json", "wal_reset_fixed", "-SkipSelfCheck"):
            self.assertIn(phrase, doc)


class InstallerOrderTests(unittest.TestCase):
    """Связывает проверяемые отдельно помощники с точками вызова в установщике."""

    def setUp(self):
        self.text = (buildinfo.installation_root(ROOT) / "install.ps1").read_text(encoding="utf-8-sig")

    def at(self, needle, start=0):
        i = self.text.find(needle, start)
        self.assertGreaterEqual(i, 0, needle)
        return i

    def test_preflight_fails_before_ffmpeg_or_any_write(self):
        install = self.text[self.at('# ================================ УСТАНОВКА'):]
        preflight = "$venvState = Get-InstallEnvironment $Target $RuntimeSpec"
        i = install.index(preflight)
        self.assertLess(i, install.index('Step "1/11"'))
        self.assertLess(i, install.index('New-Item'))
        self.assertIn('} catch { Fail $_.Exception.Message }', install[i:install.index('Step "1/11"')])
        fail = self.text[self.at('function Fail'):self.at('function Check')]
        self.assertIn('exit 1', fail)

    def test_install_does_not_remove_stray_config_or_full_backups(self):
        self.assertNotIn("Remove-StrayClaudeConfig", self.text)
        self.assertNotIn("Claude-Data\\claude_desktop_config.json", self.text)
        publish = self.at('Step "8/11"')
        self.assertLess(publish, self.at('Select-ClaudeConfig', self.at('Step "9/11"')))

    def test_runtime_is_ready_before_copying_and_venv_is_ready_before_pip(self):
        build = self.at('Initialize-PrivateRuntime $runtimeDir $runtimeDownloads $RuntimeSpec', self.at('Step "3/11"'))
        copy = self.at('Step "4/11"', build)
        venv = self.at('Initialize-PrivateVenv $venvDir $runtimePy $venvState', copy)
        self.assertLess(venv, self.at('Install-LockPhase "инструменты из lock (pip/wheel/setuptools)"', copy))
        self.assertNotIn('pip freeze', self.text)

    def test_lock_path_replaces_free_installs_and_donor_is_checked_first(self):
        step5 = self.text[self.at('Step "5/11"'):self.at('Step "8/11"')]
        for gone in ("main.zip", "refs/heads/main", "--upgrade pip wheel"):
            self.assertNotIn(gone, step5, gone)
        self.assertIn("--require-hashes --no-deps", step5)
        self.assertIn('Read-PackageLock $lockPath', step5)
        # Состав донора сверяется с lock до копирования его пакетов.
        self.assertLess(step5.index('Test-LockComposition $lock.Versions $actual'),
                        step5.index('Copy-EnvironmentPackages $donor $venvDir'))
        # Заданный -EnvironmentFrom при несовпадении — явный отказ, а не молчаливая подмена.
        self.assertIn('Fail "Среда $donor не совпадает с закреплённым lock', step5)
        # Wheel GigaAM устанавливается только после сверки SHA-256 из манифеста.
        self.assertLess(step5.index('Get-InstallFileHash $wheelFile'),
                        step5.index('pip install --disable-pip-version-check --no-deps $wheelFile'))

    def test_the_sqlite_unpack_folder_is_unique_and_only_ours_is_removed(self):
        module = (buildinfo.installation_root(ROOT) / "install-runtime.psm1").read_text(encoding="utf-8-sig")
        block = module[module.index("function Build-PrivateRuntime"):module.index("function Get-VenvState")]
        self.assertIn("NewGuid", block[block.index("$sqlTmp ="):block.index("$sqlTmp =") + 200])
        # перед распаковкой папка не удаляется (её имя уникально), убирается только своя — после распаковки и при ошибке
        self.assertLess(block.index("Expand-ZipEntries $sqlZip $sqlTmp"), block.index("Remove-DirNoFollow $sqlTmp"))

    def test_system_python_is_not_searched_any_more(self):
        for gone in ("Get-PyInfo", "$basePyExe", "winget install Python", "py -3"):
            self.assertNotIn(gone, self.text, gone)

    def test_acceptance_mode_skips_the_runtime(self):
        block = self.text[self.at('Step "3/11"'):self.at('Step "4/11"')]
        self.assertIn("if ($AcceptanceCopyOnly)", block)
        self.assertLess(block.index("if ($AcceptanceCopyOnly)"), block.index("Initialize-PrivateRuntime"))


if __name__ == "__main__":
    unittest.main()
