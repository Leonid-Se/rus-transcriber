"""Предел длины папки программы в install.ps1 (нужен PowerShell и Windows).

Функции берутся из install.ps1 разбором кода; установщик не запускается, реестр и папки не меняются.
Глубина путей среды сверяется со средой, в которой запущен тест (установленная копия или CI), только чтением."""
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import buildinfo

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = buildinfo.installation_root(ROOT) / "install.ps1"
MAX_PATH = 259
TRIAL_TARGET = 208     # папка пробы 07.12.2026: при LongPathsEnabled=1 DLL из .venv не загружались
# Путь по умолчанию %LOCALAPPDATA%\rus-transcriber при имени пользователя в 20 знаков (предел имени в Windows)
DEFAULT_TARGET = "\\".join(("C:", "Users", "u" * 20, "AppData", "Local", "rus-transcriber"))
DLL_SUFFIXES = (".dll", ".pyd")


def _shell():
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _from_installer():
    code = (
        "$errs = $null; $ast = [Management.Automation.Language.Parser]::ParseFile($env:RT_SCRIPT, [ref]$null, [ref]$errs);"
        "if ($errs) { exit 3 };"
        "$fs = @($ast.FindAll({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and "
        "$n.Name -in @('Get-InstallPathDepth', 'Get-TargetPathLimit') }, $true));"
        "if ($fs.Count -ne 2) { exit 4 };"
        "foreach ($f in $fs) { . ([scriptblock]::Create($f.Extent.Text)) };"
        "$d = Get-InstallPathDepth;"
        "Write-Output ('{0} {1} {2} {3}' -f $d.Dll, $d.File, (Get-TargetPathLimit $true), (Get-TargetPathLimit $false))")
    result = subprocess.run([_shell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", code],
                            env={**os.environ, "RT_SCRIPT": str(SCRIPT)}, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise AssertionError("разбор install.ps1: код %d %s" % (result.returncode, result.stderr[-2000:]))
    return [int(x) for x in result.stdout.split()]


def deepest(folder, name, suffixes=None):
    """Самый длинный путь файла в folder, как он лежит в папке программы под именем name: (длина, путь)."""
    best = (0, "")
    for top, _dirs, files in os.walk(folder):
        for file in files:
            if suffixes and not file.lower().endswith(suffixes):
                continue
            rel = name + "\\" + os.path.relpath(os.path.join(top, file), folder).replace("/", "\\")
            best = max(best, (len(rel), rel))
    return best


@unittest.skipUnless(os.name == "nt" and _shell(), "нужны Windows и PowerShell")
class TargetPathLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dll_depth, cls.file_depth, cls.with_long_paths, cls.without_long_paths = _from_installer()

    def test_limit_follows_environment_depth(self):
        self.assertEqual(self.with_long_paths, MAX_PATH - 1 - self.dll_depth)
        self.assertEqual(self.without_long_paths, MAX_PATH - 1 - self.file_depth)
        self.assertLessEqual(self.dll_depth, self.file_depth)

    def test_trial_long_path_is_refused_and_default_path_passes(self):
        self.assertGreater(TRIAL_TARGET, self.with_long_paths)
        for limit in (self.with_long_paths, self.without_long_paths):
            self.assertLessEqual(len(DEFAULT_TARGET) + 20, limit, "путь по умолчанию — без запаса")

    def test_check_runs_always_before_any_write(self):
        # T361-1: прерванная установка на длинном пути не должна восстанавливаться до отказа «Ничего не изменено»
        text = SCRIPT.read_text(encoding="utf-8-sig")
        self.assertEqual(text.count("$Target.Length -gt $pathLimit"), 1)
        check = text.index("if ($Target.Length -gt $pathLimit)")
        self.assertLess(text.index("$Target = Get-CanonicalInstallPath $Target"), check)
        for later in ("Open-InstallLock $Target", "Restore-PreviousRuntimePair $Target",
                      "Remove-InterruptedEnvironment $Target", 'Step "1/11"'):
            self.assertLess(check, text.index(later), later)
        self.assertNotRegex(text, re.compile(r"LongPathsEnabled\)?\s*-ne\s*1"))

    @unittest.skipIf(sys.prefix == sys.base_prefix, "тест запущен не из .venv: сверять глубину не с чем")
    def test_depth_covers_running_environment(self):
        # Установленная копия: .venv и runtime лежат в корне папки программы; CI ставит ту же среду кодом установщика
        envs = ((Path(sys.prefix), ".venv"), (Path(sys.base_prefix), "runtime"))
        dll = max(deepest(folder, name, DLL_SUFFIXES) for folder, name in envs)
        any_file = max(deepest(folder, name) for folder, name in envs)
        hint = "пересчитай Get-InstallPathDepth в install.ps1: %s (%d знаков)"
        self.assertLessEqual(dll[0], self.dll_depth, hint % (dll[1], dll[0]))
        self.assertLessEqual(any_file[0], self.file_depth, hint % (any_file[1], any_file[0]))


if __name__ == "__main__":
    unittest.main()
