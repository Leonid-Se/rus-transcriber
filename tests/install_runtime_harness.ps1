# Синтетическая проверка частного Python и SQLite в install.ps1 (запускает tests/test_install_runtime.py).
# Помощники берутся из install.ps1 разбором кода. Сеть не используется: «скачивание» идёт с file:// из папки
# $Fixtures, которую готовит тест (копия Python этого компьютера в виде пакета, архив с её sqlite3.dll и хэши).
# Установщик не запускается; настоящие папки программы и данных не затрагиваются.
param([string]$Script, [string]$Fixtures)
$ErrorActionPreference = "Continue"
$results = @()
function Check($name, $cond) { $script:results += [pscustomobject]@{ test = $name; ok = [bool]$cond } }
function Throws([scriptblock]$block) { try { & $block | Out-Null; return $false } catch { return $true } }

$base = Join-Path ([IO.Path]::GetTempPath()) ("rt-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory $base | Out-Null

# ---------- помощники и закреплённая таблица из install.ps1 ----------
$tokens = $null; $errs = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Script, [ref]$tokens, [ref]$errs)
Check "installer parses" (-not $errs)
$wanted = @("Read-RuntimeSpec", "WriteUtf8NoBom", "Test-FileHash", "Get-WebFile", "Get-VerifiedFile", "Expand-ZipEntries", "Get-RuntimeFacts",
            "Get-RuntimeIdentity", "Read-VerifiedRuntimeIdentity", "Save-RuntimeInstallReport", "Test-RuntimeOk", "Remove-DirNoFollow", "Build-PrivateRuntime", "Get-VenvState", "Assert-NoInstallLinks",
            "Get-InstallEnvironment", "Initialize-PrivateRuntime", "Initialize-PrivateVenv", "Find-EnvironmentDonor", "Copy-EnvironmentPackages",
            "Get-ReservedRuntimePath", "Save-PreviousRuntimePair", "Restore-PreviousRuntimePair", "Remove-InterruptedEnvironment",
            "Read-PackageLock", "Test-LockComposition")
$moduleFile = Join-Path (Split-Path $Script -Parent) "install-runtime.psm1"
$moduleAst = [Management.Automation.Language.Parser]::ParseFile($moduleFile, [ref]$tokens, [ref]$errs)
Check "runtime module parses" (-not $errs)
$defs = @(@($ast, $moduleAst) | ForEach-Object { $_.FindAll({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] }, $true) } |
    Where-Object { $wanted -contains $_.Name })
Check "helpers found" ($defs.Count -eq $wanted.Count)
foreach ($d in $defs) { . ([scriptblock]::Create($d.Extent.Text)) }
$manifest = Join-Path (Split-Path $Script -Parent) "runtime-versions.json"
$RealSpec = Read-RuntimeSpec $manifest
Check "runtime spec found" ($null -ne $RealSpec)
$badManifest = Join-Path $base "bad-spec.json"
$originalManifest = Get-Content -LiteralPath $manifest -Raw -Encoding UTF8
foreach ($bad in @(
    $originalManifest.Replace('"schema": 1', '"schema": 99'),
    $originalManifest.Replace('"name": "python"', '"name": "unknown"'),
    $originalManifest.Replace('"sha512":', '"missing":'),
    $originalManifest.Replace('DLLs\\sqlite3.dll', '..\\sqlite3.dll'))) {
    WriteUtf8NoBom $badManifest $bad
    Check "runtime spec rejects invalid identity or path" (Throws { Read-RuntimeSpec $badManifest })
}

# ---------- закреплённые значения: формат, источники, согласованность ----------
if ($RealSpec) {
    Check "pin: python sha512 is 128 hex" ($RealSpec.PythonSha512 -match '^[0-9a-f]{128}$')
    foreach ($k in @("SqliteZipSha256", "SqliteZipSha3", "SqliteDllSha256")) { Check "pin: $k is 64 hex" ($RealSpec[$k] -match '^[0-9a-f]{64}$') }
    Check "pin: python version is 3.13.x" ($RealSpec.PythonVersion -match '^3\.13\.\d+$')
    $pu = [Uri]$RealSpec.PythonUrl; $su = [Uri]$RealSpec.SqliteUrl
    Check "pin: sources are https on api.nuget.org and sqlite.org only" ($pu.Scheme -eq "https" -and $pu.Host -eq "api.nuget.org" -and $su.Scheme -eq "https" -and $su.Host -eq "sqlite.org")
    Check "pin: python url names the pinned version" ($pu.AbsolutePath -like "*/python/$($RealSpec.PythonVersion)/python.$($RealSpec.PythonVersion).nupkg")
    $sv = [int[]]($RealSpec.SqliteVersion -split '\.')
    $code = "{0}{1:00}{2:00}00" -f $sv[0], $sv[1], $sv[2]
    Check "pin: sqlite url names the pinned version" ($su.AbsolutePath -like "*/sqlite-dll-win-x64-$code.zip")
}

# ---------- хэши и скачивание ----------
$d1 = Join-Path $base "hash"; New-Item -ItemType Directory $d1 | Out-Null
$f = Join-Path $d1 "a.bin"; [IO.File]::WriteAllBytes($f, [byte[]](1..200))
$h256 = (Get-FileHash $f -Algorithm SHA256).Hash
Check "hash: match, any case" ((Test-FileHash $f "SHA256" $h256) -and (Test-FileHash $f "SHA256" $h256.ToLower()))
Check "hash: mismatch and missing file are false" (-not (Test-FileHash $f "SHA256" ("0" * 64)) -and -not (Test-FileHash (Join-Path $d1 "none") "SHA256" $h256))
$dest = Join-Path $d1 "got\b.bin"; $uri = ([Uri]$f).AbsoluteUri
Get-VerifiedFile $uri $dest "SHA256" $h256
Check "download: file arrives with the right hash" (Test-FileHash $dest "SHA256" $h256)
Remove-Item $f -Force
Get-VerifiedFile $uri $dest "SHA256" $h256
Check "download: a good file already there is not fetched again" (Test-FileHash $dest "SHA256" $h256)
[IO.File]::WriteAllBytes($f, [byte[]](5..99))
$dest2 = Join-Path $d1 "got\c.bin"
Check "download: wrong hash throws" (Throws { Get-VerifiedFile $uri $dest2 "SHA256" $h256 })
Check "download: wrong file is not left behind (no file, no .part)" (-not (Test-Path $dest2) -and -not (Get-ChildItem (Split-Path $dest2) -Filter "c.bin.part-*"))
$lock = [IO.File]::Open($dest, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
try {
    Check "download: a locked cache file cannot be replaced" (Throws { Get-VerifiedFile $uri $dest "SHA256" (Get-FileHash $f).Hash })
} finally { $lock.Dispose() }
Check "download: locked file stays intact, temporary download removed" ((Test-FileHash $dest "SHA256" $h256) -and -not (Get-ChildItem (Split-Path $dest) -Filter "b.bin.part-*"))

# ---------- безопасная распаковка ----------
Add-Type -AssemblyName System.IO.Compression
function New-TestZip([string]$Path, [string[]]$Names, [hashtable]$Attributes = @{}) {
    $fs = [IO.File]::Create($Path); $za = New-Object IO.Compression.ZipArchive($fs, [IO.Compression.ZipArchiveMode]::Create)
    foreach ($n in $Names) {
        $e = $za.CreateEntry($n)
        if ($Attributes.ContainsKey($n)) { $e.ExternalAttributes = $Attributes[$n] }
        if ($n.EndsWith('/')) { continue }
        $w = New-Object IO.StreamWriter($e.Open())
        $w.Write("x " + $n)
        $w.Dispose()
    }
    $za.Dispose(); $fs.Dispose()
}
$z1 = Join-Path $base "ok.zip"; $x1 = Join-Path $base "x1"
New-TestZip $z1 @("tools/python.exe", "tools/DLLs/a.dll", "tools/Lib/pkg/m.py", "other/skip.txt", "tools/", "readme.txt")
$n = Expand-ZipEntries $z1 $x1 "tools/"
Check "unzip: only entries under the prefix, nested folders created" ($n -eq 3 -and (Test-Path "$x1\python.exe") -and (Test-Path "$x1\DLLs\a.dll") -and (Test-Path "$x1\Lib\pkg\m.py") -and -not (Test-Path "$x1\skip.txt") -and -not (Test-Path "$x1\readme.txt"))
$x1b = Join-Path $base "x1b"
Check "unzip: empty prefix takes everything" ((Expand-ZipEntries $z1 $x1b "") -eq 5)
foreach ($bad in @("tools/../../evil.txt", "tools/..\..\evil2.txt", "tools//abs.txt", "tools/C:/evil3.txt", "tools/a:stream.txt")) {
    $zb = Join-Path $base "bad.zip"; Remove-Item $zb -Force -ErrorAction SilentlyContinue
    New-TestZip $zb @("tools/fine.txt", $bad)
    $xb = Join-Path $base ("xb" + [guid]::NewGuid().ToString("N").Substring(0, 6))
    Check "unzip: refuses unsafe name $bad before extracting anything" (
        (Throws { Expand-ZipEntries $zb $xb "tools/" }) -and -not (Test-Path -LiteralPath $xb))
}
Check "unzip: nothing written outside the destination" (-not (Test-Path (Join-Path $base "evil.txt")) -and -not (Test-Path (Join-Path $base "evil2.txt")) -and -not (Test-Path "C:\evil3.txt"))

$unsafeArchives = @(
    @{ name = "unix symlink outside prefix"; entries = @("tools/fine.txt", "other/link"); attrs = @{ "other/link" = (0xA000 -shl 16) } },
    @{ name = "Windows reparse point"; entries = @("tools/fine.txt", "tools/link"); attrs = @{ "tools/link" = 0x400 } },
    @{ name = "duplicate target"; entries = @("tools/File.txt", "tools/file.txt"); attrs = @{} },
    @{ name = "file where a directory is needed"; entries = @("tools/pkg", "tools/pkg/file.txt"); attrs = @{} }
)
foreach ($case in $unsafeArchives) {
    $id = [guid]::NewGuid().ToString("N")
    $zip = Join-Path $base "$id.zip"
    $target = Join-Path $base $id
    New-TestZip $zip $case.entries $case.attrs
    Check "unzip: refuses $($case.name) before extracting anything" (
        (Throws { Expand-ZipEntries $zip $target "tools/" }) -and -not (Test-Path -LiteralPath $target))
}
$existing = Join-Path $base "existing"
New-Item -ItemType Directory -Path $existing | Out-Null
$existingFile = Join-Path $existing "python.exe"
[IO.File]::WriteAllText($existingFile, "existing")
Check "unzip: refuses to overwrite an existing file" (
    (Throws { Expand-ZipEntries $z1 $existing "tools/" }) -and
    [IO.File]::ReadAllText($existingFile) -eq "existing" -and
    -not (Test-Path -LiteralPath (Join-Path $existing "DLLs")))

# ---------- что видит Python ----------
$fix = Get-Content (Join-Path $Fixtures "spec.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$pyReal = [string]$fix.python_exe
$facts = Get-RuntimeFacts $pyReal $RealSpec.SqliteDllPath
Check "facts: real python answers (version, 64 bit, sqlite, own dll)" ($facts -and $facts.python -match '^\d+\.\d+\.\d+$' -and [int]$facts.bits -eq 64 -and $facts.sqlite -and [bool]$facts.dll_ok)
Check "facts: missing python gives null" ($null -eq (Get-RuntimeFacts (Join-Path $base "none\python.exe") $RealSpec.SqliteDllPath))
$fake = Join-Path $base "fake\python.exe"; New-Item -ItemType Directory (Split-Path $fake) | Out-Null; Set-Content $fake "not an exe"
Check "facts: file that is not python gives null" ($null -eq (Get-RuntimeFacts $fake $RealSpec.SqliteDllPath))

# ---------- паспорт: идентичность проверяется до попытки запуска Python ----------
$identityDir = Join-Path $base "identity"
New-Item -ItemType Directory -Path $identityDir | Out-Null
$identityPath = Join-Path $identityDir "runtime-info.json"
Check "identity: missing passport is refused" (-not (Read-VerifiedRuntimeIdentity $identityDir $RealSpec))
$identity = Get-RuntimeIdentity $RealSpec
WriteUtf8NoBom $identityPath ($identity | ConvertTo-Json)
Check "identity: exact identity is accepted" ([bool](Read-VerifiedRuntimeIdentity $identityDir $RealSpec))
Save-RuntimeInstallReport $identityDir $RealSpec ([pscustomobject]@{ selfcheck_ok = $true })
$reported = Read-VerifiedRuntimeIdentity $identityDir $RealSpec
Check "identity: report preserves the passport and leaves no temporary file" (
    $reported.last_install.selfcheck_ok -eq $true -and @(Get-ChildItem -LiteralPath $identityDir -Force).Count -eq 1)
$locked = [IO.File]::Open($identityPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
try {
    $oldReport = [IO.File]::ReadAllText($identityPath)
    Check "identity: failure to replace preserves the existing passport" (
        (Throws { Save-RuntimeInstallReport $identityDir $RealSpec ([pscustomobject]@{ selfcheck_ok = $false }) }) -and
        [IO.File]::ReadAllText($identityPath) -ceq $oldReport -and
        @(Get-ChildItem -LiteralPath $identityDir -Force).Count -eq 1)
} finally { $locked.Dispose() }
foreach ($key in @("provider", "sqlite_zip_sha3_256", "python_package_sha512", "sqlite_dll_path", "schema")) {
    $changed = $identity[$key]
    $identity[$key] = "unknown"
    WriteUtf8NoBom $identityPath ($identity | ConvertTo-Json)
    Check "identity: changed $key is refused" (-not (Read-VerifiedRuntimeIdentity $identityDir $RealSpec))
    $identity[$key] = $changed
}
$identity["provider"] = @("nuget")
WriteUtf8NoBom $identityPath ($identity | ConvertTo-Json)
Check "identity: array instead of string is refused" (-not (Read-VerifiedRuntimeIdentity $identityDir $RealSpec))
$identity["provider"] = $RealSpec.Provider
$identity.Remove("sqlite_zip_sha3_256")
WriteUtf8NoBom $identityPath ($identity | ConvertTo-Json)
Check "identity: missing hash is refused" (-not (Read-VerifiedRuntimeIdentity $identityDir $RealSpec))
WriteUtf8NoBom $identityPath "{"
Check "identity: damaged JSON is refused" (-not (Read-VerifiedRuntimeIdentity $identityDir $RealSpec))

# ---------- сборка runtime из файлов fixtures (file://) ----------
$spec = @{
    Provider = "nuget"
    PythonVersion = [string]$fix.python_version; PythonUrl = [string]$fix.python_url; PythonSha512 = [string]$fix.python_sha512
    SqliteVersion = [string]$fix.sqlite_version; SqliteUrl = [string]$fix.sqlite_url; SqliteZipSha256 = [string]$fix.sqlite_zip_sha256
    SqliteZipSha3 = [string]$fix.sqlite_zip_sha3; SqliteDllSha256 = [string]$fix.sqlite_dll_sha256
    SqliteDllPath = $RealSpec.SqliteDllPath
}
function Copy-Spec($s, $over) { $c = @{}; foreach ($k in $s.Keys) { $c[$k] = $s[$k] }; foreach ($k in $over.Keys) { $c[$k] = $over[$k] }; return $c }
$rt = Join-Path $base "rt1"; $dl = Join-Path $base "dl1"
$built = $true
try { Build-PrivateRuntime "$rt.new" $dl $spec } catch { $built = $false; $buildErr = $_.Exception.Message }
Check "build: runtime assembled from the pinned package and sqlite archive" $built
if (-not $built) { $global:Diag = "build error: $buildErr" }
Check "build: result passes Test-RuntimeOk (version, sqlite, own dll, dll hash)" (Test-RuntimeOk "$rt.new" $spec)
Check "build: native dll kept next to the new one" (Test-Path "$rt.new\DLLs\sqlite3.dll.cpython-$($spec.PythonVersion)-orig")
$info = $null; try { $info = Get-Content "$rt.new\runtime-info.json" -Raw -Encoding UTF8 | ConvertFrom-Json } catch { }
Check "build: runtime-info.json says what was installed" ($info -and $info.python -eq $spec.PythonVersion -and $info.sqlite -eq $spec.SqliteVersion -and $info.sqlite_dll_sha256 -eq $spec.SqliteDllSha256 -and $info.by -eq "install.ps1")
Check "build: Test-RuntimeOk is false for another sqlite version" (-not (Test-RuntimeOk "$rt.new" (Copy-Spec $spec @{ SqliteVersion = "0.0.1" })))
Check "build: Test-RuntimeOk is false when the dll hash is not the pinned one" (-not (Test-RuntimeOk "$rt.new" (Copy-Spec $spec @{ SqliteDllSha256 = ("0" * 64) })))
Check "build: Test-RuntimeOk is false for an empty folder" (-not (Test-RuntimeOk (Join-Path $base "nothing") $spec))

$neg = @(
    @{ n = "wrong package hash"; over = @{ PythonSha512 = ("0" * 128) } },
    @{ n = "wrong archive sha256"; over = @{ SqliteZipSha256 = ("0" * 64) } },
    @{ n = "wrong archive sha3-256"; over = @{ SqliteZipSha3 = ("0" * 64) } },
    @{ n = "wrong dll sha256"; over = @{ SqliteDllSha256 = ("0" * 64) } }
)
$i = 0
foreach ($c in $neg) {
    $i++; $nd = Join-Path $base "neg$i"
    $bs = Copy-Spec $spec $c.over
    $threw = Throws { Build-PrivateRuntime "$nd.new" (Join-Path $base "dl-neg$i") $bs }
    Check "build: $($c.n) is refused and leaves no runtime.new" ($threw -and -not (Test-Path "$nd.new"))
}
$left = Join-Path $base "left.new"; New-Item -ItemType Directory $left | Out-Null; Set-Content (Join-Path $left "mine.txt") "keep"
Check "build: an existing runtime.new is refused and not touched" ((Throws { Build-PrivateRuntime $left (Join-Path $base "dl-left") $spec }) -and (Test-Path (Join-Path $left "mine.txt")))

# ---------- .venv: чья она ----------
function New-FakeVenv([string]$Dir, [string]$PyHome, [string]$Ver, [bool]$WithPython = $true) {
    New-Item -ItemType Directory (Join-Path $Dir "Scripts") -Force | Out-Null
    if ($WithPython) { Set-Content (Join-Path $Dir "Scripts\python.exe") "x" }
    New-Item -ItemType Directory (Join-Path $Dir "Lib\site-packages\pip") -Force | Out-Null
    Set-Content (Join-Path $Dir "pyvenv.cfg") ("home = $PyHome`r`ninclude-system-site-packages = false`r`nversion = $Ver`r`n") -Encoding UTF8
}
$runtime = Join-Path $base "prog\runtime"
Check "venv: no folder is missing" ((Get-VenvState (Join-Path $base "prog\.venv") $runtime "3.13.17") -eq "missing")
$v1 = Join-Path $base "v1"; New-FakeVenv $v1 $runtime "3.13.17"
Check "venv: built on this runtime and version is ok" ((Get-VenvState $v1 $runtime "3.13.17") -eq "ok")
Check "venv: home with trailing slash and other case is ok" ((Get-VenvState $v1 ($runtime.ToUpper() + "\") "3.13.17") -eq "ok")
$v2 = Join-Path $base "v2"; New-FakeVenv $v2 "C:\Program Files\Python312" "3.12.10"
Check "venv: built on a system python is foreign" ((Get-VenvState $v2 $runtime "3.13.17") -eq "foreign")
$v3 = Join-Path $base "v3"; New-FakeVenv $v3 $runtime "3.13.16"
Check "venv: same runtime folder but another python version is foreign" ((Get-VenvState $v3 $runtime "3.13.17") -eq "foreign")
$v4 = Join-Path $base "v4"; New-FakeVenv $v4 $runtime "3.13.17" $false
Check "venv: no python.exe in it is foreign" ((Get-VenvState $v4 $runtime "3.13.17") -eq "foreign")
$v5 = Join-Path $base "v5"; New-Item -ItemType Directory $v5 | Out-Null
Check "venv: folder without pyvenv.cfg is foreign" ((Get-VenvState $v5 $runtime "3.13.17") -eq "foreign")
$v6 = Join-Path $base "v6"; New-FakeVenv $v6 $runtime "3.13.17"; Remove-Item -LiteralPath (Join-Path $v6 "Lib") -Recurse
Check "venv: interrupted before ensurepip (no pip) is foreign" ((Get-VenvState $v6 $runtime "3.13.17") -eq "foreign")

# ---------- чистая установка и обновление (помощники, без запуска install.ps1) ----------
$program = Join-Path $base "program"
$runtime = Join-Path $program "runtime"; $runtimePy = Join-Path $runtime "python.exe"
$venv = Join-Path $program ".venv"; $download = Join-Path $program "cache\runtime-dl"
foreach ($version in @("3.12.10", "3.13.17")) {
    $old = Join-Path $base "old-$version"
    New-FakeVenv (Join-Path $old ".venv") "C:\Program Files\Python" $version
    Set-Content "$old\server.py" "old code"
    $before = @(Get-ChildItem $old -Recurse -Force -File | Get-FileHash | ForEach-Object { $_.Hash }) -join ","
    $message = ""
    try { $null = Get-InstallEnvironment $old $RealSpec } catch { $message = $_.Exception.Message }
    Check "foreign ${version}: refused with the separate procedure message" ($message -eq "Эта установка перейдёт на Python 3.13 + SQLite 3.54.1 отдельной разовой процедурой, установщик её не меняет: обратитесь к владельцу проекта.")
    $after = @(Get-ChildItem $old -Recurse -Force -File | Get-FileHash | ForEach-Object { $_.Hash }) -join ","
    Check "foreign ${version}: old code and environment intact, no cache or runtime" ($before -eq $after -and -not (Test-Path "$old\cache") -and -not (Test-Path "$old\runtime"))
}

$outside = Join-Path $base "outside"
New-Item -ItemType Directory $outside | Out-Null
Set-Content "$outside\user.txt" "keep"
foreach ($relative in @("outer", "program", "program\runtime", "program\runtime.new", "program\cache", "program\cache\runtime-dl")) {
    $link = Join-Path $base $relative
    New-Item -ItemType Directory (Split-Path $link -Parent) -Force | Out-Null
    cmd /c mklink /J "$link" "$outside" | Out-Null
    Check "junction fixture: $relative" ($LASTEXITCODE -eq 0)
    $candidate = if ($relative -eq "outer") { Join-Path $link "not-yet-created" } else { $program }
    try {
        Check "preflight: rejects junction $relative before writing through it" ((Throws { Get-InstallEnvironment $candidate $spec }) -and
            @(Get-ChildItem $outside -Force).Count -eq 1 -and (Get-Content "$outside\user.txt") -eq "keep")
    } finally { cmd /c rmdir "$link" | Out-Null }
}
$state = Get-InstallEnvironment $program $spec
Check "clean: no .venv yet" ($state -eq "missing")
try {
    $created = Initialize-PrivateRuntime $runtime $download $spec
    Initialize-PrivateVenv $venv $runtimePy $state
    $facts = Get-RuntimeFacts "$venv\Scripts\python.exe" $spec.SqliteDllPath
    Check "clean: installed Python and SQLite match, and .venv uses the private runtime" ($created -and
        -not (Test-Path "$runtime.new") -and (Get-InstallEnvironment $program $spec) -eq "ok" -and
        $facts.python -eq $spec.PythonVersion -and $facts.sqlite -eq $spec.SqliteVersion -and $facts.dll_ok)
} catch {
    Check "clean: $($_.Exception.Message)" $false
}

if (Test-Path "$venv\pyvenv.cfg") {
    # Обычное обновление использует установленное окружение. Никакая сборка заново здесь не нужна.
    Set-Content "$venv\Lib\site-packages\existing.txt" "keep"
    $cfg = [IO.File]::ReadAllText("$venv\pyvenv.cfg")
    $state = Get-InstallEnvironment $program $spec
    Check "update: reuses verified runtime without downloading" (-not (Initialize-PrivateRuntime $runtime (Join-Path $base "unused") $spec) -and
        -not (Test-Path (Join-Path $base "unused")))
    try {
        Initialize-PrivateVenv $venv (Join-Path $base "unused\python.exe") $state
        Check "update: keeps existing .venv and its packages" (([IO.File]::ReadAllText("$venv\pyvenv.cfg") -eq $cfg) -and
            (Get-Content "$venv\Lib\site-packages\existing.txt") -eq "keep")
    } catch { Check "update: must not try to create the existing .venv" $false }
    # Несовпадение версии штатно останавливает следующий запуск до замены runtime, кода и пакетов.
    Check "update: wrong SQLite refused, existing environment and DLL kept" ((Throws {
        Get-InstallEnvironment $program (Copy-Spec $spec @{ SqliteVersion = "0.0.1" })
    }) -and (Test-FileHash "$runtime\DLLs\sqlite3.dll" "SHA256" $spec.SqliteDllSha256) -and (Test-Path "$venv\Lib\site-packages\existing.txt"))
}

# ---------- новая среда из пакетов готовой установки этого компьютера (без скачивания) ----------
if ((Get-InstallEnvironment $program $spec) -eq "ok") {
    $donorHashes = @(Get-ChildItem $program -Recurse -Force -File | Get-FileHash | ForEach-Object { $_.Path + $_.Hash }) -join ","
    $second = Join-Path $base "second"
    $secondRuntime = Join-Path $second "runtime"; $secondVenv = Join-Path $second ".venv"
    Check "donor: own folder is not a donor" ($null -eq (Find-EnvironmentDonor @($program) $program $spec))
    Check "donor: another Python version is not a donor" ($null -eq (Find-EnvironmentDonor @($program) $second (Copy-Spec $spec @{ PythonVersion = "3.13.99" })))
    Check "donor: missing folder is skipped, the ready installation is found" ((Find-EnvironmentDonor @("", (Join-Path $base "nothing"), $program) $second $spec) -eq $program)
    Set-Content (Join-Path $program "install-operation.json") "{}"
    Check "donor: installation in progress is not a donor" ($null -eq (Find-EnvironmentDonor @($program) $second $spec))
    Remove-Item (Join-Path $program "install-operation.json")
    try {
        $state2 = Get-InstallEnvironment $second $spec
        $null = Initialize-PrivateRuntime $secondRuntime (Join-Path $second "cache\runtime-dl") $spec
        Initialize-PrivateVenv $secondVenv (Join-Path $secondRuntime "python.exe") $state2 -WithoutPip
        Check "donor: venv without pip is not ready yet" ((Get-VenvState $secondVenv $secondRuntime $spec.PythonVersion) -eq "foreign")
        $copied = Copy-EnvironmentPackages $program $secondVenv
        $facts2 = Get-RuntimeFacts "$secondVenv\Scripts\python.exe" $spec.SqliteDllPath
        Check "donor: packages copied, the new venv runs on its own runtime" ($copied -gt 0 -and
            (Get-Content "$secondVenv\Lib\site-packages\existing.txt") -eq "keep" -and
            (Get-InstallEnvironment $second $spec) -eq "ok" -and $facts2.base -ieq $secondRuntime -and $facts2.dll_ok)
        Check "donor: a finished copy leaves no copying mark" (-not (Test-Path "$secondVenv\rus-transcriber-copying"))
        Check "donor: a second copy into a filled venv is refused" (Throws { Copy-EnvironmentPackages $program $secondVenv })
        # обрыв посреди копирования: метка осталась, папка pip уже есть — среда всё равно недостроена
        Set-Content "$secondVenv\rus-transcriber-copying" ""
        Check "donor: an interrupted copy (mark left, pip present) is not ok" ((Get-VenvState $secondVenv $secondRuntime $spec.PythonVersion) -eq "foreign")
        Remove-InterruptedEnvironment $second $true $spec
        Check "donor: an interrupted copy is removed on a clean retry" (-not (Test-Path -LiteralPath $secondVenv) -and (Test-Path -LiteralPath $secondRuntime))
    } catch { Check "donor: $($_.Exception.Message)" $false }
    $outsideDonor = Join-Path $base "outside-donor"; New-Item -ItemType Directory $outsideDonor | Out-Null; Set-Content "$outsideDonor\user.txt" "keep"
    $donorLink = Join-Path $venv "Lib\site-packages\linked"
    cmd /c mklink /J "$donorLink" "$outsideDonor" | Out-Null
    try {
        $third = Join-Path $base "third\.venv\Lib\site-packages"; New-Item -ItemType Directory $third -Force | Out-Null
        Check "donor: a junction inside the donor stops the copy and is not followed" ((Throws { Copy-EnvironmentPackages $program (Join-Path $base "third\.venv") }) -and
            -not (Test-Path (Join-Path $third "linked\user.txt")))
    } finally { cmd /c rmdir "$donorLink" | Out-Null }
    $donorAfter = @(Get-ChildItem $program -Recurse -Force -File | Get-FileHash | ForEach-Object { $_.Path + $_.Hash }) -join ","
    Check "donor: the ready installation is only read" ($donorAfter -eq $donorHashes)
} else { Check "donor: the ready installation for the donor checks was built" $false }

# чужая папка распаковки SQLite в кэше не удаляется (своя папка с уникальным именем)
$dl2 = Join-Path $base "dl2"; $foreign = Join-Path $dl2 ("sqlite-" + $spec.SqliteVersion + "-unpacked"); New-Item -ItemType Directory $foreign -Force | Out-Null; Set-Content (Join-Path $foreign "mine.txt") "keep"
$built2 = $true; try { Build-PrivateRuntime (Join-Path $base "rt2.new") $dl2 $spec } catch { $built2 = $false }
Check "build: a folder that was already in the download cache is left alone, ours is removed" ($built2 -and (Test-Path (Join-Path $foreign "mine.txt")) -and @(Get-ChildItem $dl2 -Directory -Filter "sqlite-*-unpacked-*").Count -eq 0)

# T303-111: готовый файл с ожидаемым именем и другим хэшем не заменяется и не удаляется (откуда он, неизвестно)
$dl3 = Join-Path $base "dl3"; New-Item -ItemType Directory $dl3 | Out-Null
$mine = Join-Path $dl3 "python.$($spec.PythonVersion).nupkg"; [IO.File]::WriteAllBytes($mine, [byte[]](9, 8, 7))
$mineHash = (Get-FileHash $mine -Algorithm SHA512).Hash
$why = ""; try { Get-VerifiedFile $spec.PythonUrl $mine "SHA512" $spec.PythonSha512 } catch { $why = $_.Exception.Message }
Check "cache: an existing file with another hash is refused with a Russian message" ($why -match "не заменяет" -and $why -match [regex]::Escape($mine))
Check "cache: that file stays untouched, no temporary download" ((Get-FileHash $mine -Algorithm SHA512).Hash -eq $mineHash -and -not (Get-ChildItem $dl3 -Filter "*.part-*"))
$built3 = $true; try { Build-PrivateRuntime (Join-Path $base "rt3.new") $dl3 $spec } catch { $built3 = $false }
Check "cache: the runtime build refuses and leaves the foreign file and no half-built folder" (-not $built3 -and (Get-FileHash $mine -Algorithm SHA512).Hash -eq $mineHash -and -not (Test-Path (Join-Path $base "rt3.new")))
$existingDest = Join-Path $dl3 "taken.bin"; [IO.File]::WriteAllBytes($existingDest, [byte[]](1, 2))
Check "cache: the downloader itself never overwrites an existing file" ((Throws { Get-WebFile $uri $existingDest }) -and (Get-Item $existingDest).Length -eq 2 -and -not (Get-ChildItem $dl3 -Filter "taken.bin.part-*"))

# Два разных состава среды проверяются без запуска подставных исполняемых файлов.
$pair = Join-Path $base "pair"
$pairRuntime = Join-Path $pair "runtime"
$pairVenv = Join-Path $pair ".venv"
New-Item -ItemType Directory -Path $pair, $pairRuntime, $pairVenv | Out-Null
[IO.File]::WriteAllText((Join-Path $pairRuntime "version.txt"), "A")
[IO.File]::WriteAllText((Join-Path $pairVenv "version.txt"), "A")
[IO.File]::WriteAllText((Join-Path $pair "environment-files.json"), "A")
$reserveName = "environment.previous-" + [Guid]::NewGuid().ToString("N")
Save-PreviousRuntimePair $pair $reserveName
Check "pair: old runtime and venv moved out together before the new build" (
    -not (Test-Path -LiteralPath $pairRuntime) -and -not (Test-Path -LiteralPath $pairVenv) -and
    -not (Test-Path -LiteralPath (Join-Path $pair "environment-files.json")))
New-Item -ItemType Directory -Path $pairRuntime, $pairVenv | Out-Null
[IO.File]::WriteAllText((Join-Path $pairRuntime "version.txt"), "B")
[IO.File]::WriteAllText((Join-Path $pairVenv "version.txt"), "B")
[IO.File]::WriteAllText((Join-Path $pair "environment-files.json"), "B")
Restore-PreviousRuntimePair $pair $reserveName
Check "pair: rollback restores both old components and inventory to exact original paths" (
    [IO.File]::ReadAllText((Join-Path $pairRuntime "version.txt")) -eq "A" -and
    [IO.File]::ReadAllText((Join-Path $pairVenv "version.txt")) -eq "A" -and
    [IO.File]::ReadAllText((Join-Path $pair "environment-files.json")) -eq "A")
$interrupted = @(Get-ChildItem -LiteralPath $pair -Directory -Filter "environment.interrupted-*")
Check "pair: interrupted new files are preserved" (
    $interrupted.Count -eq 1 -and [IO.File]::ReadAllText((Join-Path $interrupted[0].FullName "runtime\version.txt")) -eq "B")

# T349-7: остатки прерванного запуска той же операции убираются и строятся заново
$left = Join-Path $base "interrupted"
foreach ($case in @("clean-partial", "clean-nopip", "clean-ok", "update-partial")) {
    if (Test-Path -LiteralPath $left) { [IO.Directory]::Delete($left, $true) }
    $leftRuntime = Join-Path $left "runtime"
    $leftVenv = Join-Path $left ".venv"
    New-Item -ItemType Directory -Path (Join-Path $left "runtime.new\Lib"), (Join-Path $leftVenv "Scripts"), $leftRuntime | Out-Null
    [IO.File]::WriteAllText((Join-Path $left "runtime.new\Lib\part.py"), "partial")
    [IO.File]::WriteAllText((Join-Path $leftVenv "Scripts\python.exe"), "launcher")
    if ($case -cin @("clean-ok", "clean-nopip")) {
        [IO.File]::WriteAllText((Join-Path $leftVenv "pyvenv.cfg"), "home = $leftRuntime`nversion = $($RealSpec.PythonVersion)`n")
    }
    if ($case -eq "clean-ok") { New-Item -ItemType Directory (Join-Path $leftVenv "Lib\site-packages\pip") | Out-Null }
    Remove-InterruptedEnvironment $left ($case -ne "update-partial") $RealSpec
    Check "interrupted ${case}: runtime.new of the open operation is removed" (-not (Test-Path -LiteralPath (Join-Path $left "runtime.new")))
    Check "interrupted ${case}: .venv is removed only when half-built on a clean installation" (
        (Test-Path -LiteralPath (Join-Path $leftVenv "Scripts\python.exe")) -eq ($case -cnotin @("clean-partial", "clean-nopip")))
    Check "interrupted ${case}: runtime stays" (Test-Path -LiteralPath $leftRuntime)
}

# ---------- lock пакетов: разбор и сверка состава (без сети и запуска установщика) ----------
$lockFix = Join-Path $base "lock.txt"
$hA = "a" * 64; $hB = "b" * 64; $hC = "c" * 64
WriteUtf8NoBom $lockFix ("# комментарий`npip==26.3 --hash=sha256:$hA`nWheel==0.48.0 --hash=sha256:$hB`n# --- sdist-only: тест`nantlr4-python3-runtime==4.9.3 --hash=sha256:$hC`n")
$parsed = Read-PackageLock $lockFix
Check "lock: names normalized, wheel and sdist sections split" ($parsed.Versions["pip"] -eq "26.3" -and $parsed.Versions["wheel"] -eq "0.48.0" -and $parsed.WheelLines.Count -eq 2 -and $parsed.SdistLines.Count -eq 1 -and $parsed.Lines["wheel"] -like "Wheel==0.48.0*")
Check "lock: duplicate name is refused" (Throws { WriteUtf8NoBom $lockFix "pip==1 --hash=sha256:$hA`npip==2 --hash=sha256:$hB`n"; Read-PackageLock $lockFix })
Check "lock: line without hash is refused" (Throws { WriteUtf8NoBom $lockFix "pip==1`n"; Read-PackageLock $lockFix })
Check "lock: short hash is refused" (Throws { WriteUtf8NoBom $lockFix "pip==1 --hash=sha256:abc`n"; Read-PackageLock $lockFix })
$realLock = Read-PackageLock (Join-Path (Split-Path $Script -Parent) "requirements-lock-windows.txt")
Check "lock: the shipped lock parses and pins the installer-critical packages" (
    $realLock.Versions.Count -gt 100 -and $realLock.Versions["pip"] -and $realLock.Versions["wheel"] -and
    $realLock.Versions["setuptools"] -and $realLock.Versions["torch"] -and $realLock.Versions["faster-whisper"] -and
    $realLock.Versions["onnxruntime-openvino"] -eq "1.24.1" -and -not $realLock.Versions.ContainsKey("onnxruntime") -and
    -not $realLock.Versions.ContainsKey("onnxruntime-directml") -and $realLock.SdistLines.Count -eq 1)
$expected = @{ pip = "26.3"; wheel = "0.48.0" }
Check "composition: exact match passes" ($null -eq (Test-LockComposition $expected @{ pip = "26.3"; wheel = "0.48.0"; gigaam = "1.0.0" } @("gigaam")))
Check "composition: wrong version is named" ((Test-LockComposition $expected @{ pip = "26.2"; wheel = "0.48.0" }) -like "*pip*")
Check "composition: missing package is named" ((Test-LockComposition $expected @{ pip = "26.3" }) -like "*wheel*")
Check "composition: extra package is named" ((Test-LockComposition $expected @{ pip = "26.3"; wheel = "0.48.0"; onnxruntime = "1.24.1" }) -like "*onnxruntime*")
Check "composition: empty version counts as absent, not extra" ($null -eq (Test-LockComposition $expected @{ pip = "26.3"; wheel = "0.48.0"; onnxruntime = "" } @()))

$results | Format-Table -AutoSize | Out-String -Width 200
if ($global:Diag) { $global:Diag }
if (Test-Path -LiteralPath $base) { Remove-Item -LiteralPath $base -Recurse -Force -ErrorAction SilentlyContinue }
if (Test-Path -LiteralPath $base) { "не удалось удалить временную папку: $base" }
$bad = @($results | Where-Object { -not $_.ok }).Count
"FAILED: $bad"
if ($bad) { exit 1 }
exit 0
