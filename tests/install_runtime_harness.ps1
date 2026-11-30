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
$wanted = @("WriteUtf8NoBom", "Test-FileHash", "Get-WebFile", "Get-VerifiedFile", "Expand-ZipEntries", "Get-RuntimeFacts",
            "Test-RuntimeOk", "Remove-DirNoFollow", "Build-PrivateRuntime", "Get-VenvState", "Assert-NoInstallLinks",
            "Get-InstallEnvironment", "Initialize-PrivateRuntime", "Initialize-PrivateVenv", "Test-OnlyOurServer",
            "Remove-StrayClaudeConfig")
$defs = @($ast.FindAll({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] }, $true) |
    Where-Object { $wanted -contains $_.Name })
Check "helpers found" ($defs.Count -eq $wanted.Count)
foreach ($d in $defs) { . ([scriptblock]::Create($d.Extent.Text)) }
$specStmt = @($ast.FindAll({ param($n) $n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Left.Extent.Text -eq '$RuntimeSpec' }, $true))
Check "runtime spec found" ($specStmt.Count -eq 1)
$RealSpec = $null
if ($specStmt.Count -eq 1) { $RealSpec = Invoke-Expression ($specStmt[0].Right.Extent.Text) }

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
function New-TestZip([string]$Path, [string[]]$Names) {
    $fs = [IO.File]::Create($Path); $za = New-Object IO.Compression.ZipArchive($fs, [IO.Compression.ZipArchiveMode]::Create)
    foreach ($n in $Names) {
        $e = $za.CreateEntry($n); $w = New-Object IO.StreamWriter($e.Open()); $w.Write("x " + $n); $w.Dispose()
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
    Check "unzip: refuses unsafe name $bad" (Throws { Expand-ZipEntries $zb $xb "tools/" })
}
Check "unzip: nothing written outside the destination" (-not (Test-Path (Join-Path $base "evil.txt")) -and -not (Test-Path (Join-Path $base "evil2.txt")) -and -not (Test-Path "C:\evil3.txt"))

# ---------- что видит Python ----------
$fix = Get-Content (Join-Path $Fixtures "spec.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$pyReal = [string]$fix.python_exe
$facts = Get-RuntimeFacts $pyReal
Check "facts: real python answers (version, 64 bit, sqlite, own dll)" ($facts -and $facts.python -match '^\d+\.\d+\.\d+$' -and [int]$facts.bits -eq 64 -and $facts.sqlite -and [bool]$facts.dll_ok)
Check "facts: missing python gives null" ($null -eq (Get-RuntimeFacts (Join-Path $base "none\python.exe")))
$fake = Join-Path $base "fake\python.exe"; New-Item -ItemType Directory (Split-Path $fake) | Out-Null; Set-Content $fake "not an exe"
Check "facts: file that is not python gives null" ($null -eq (Get-RuntimeFacts $fake))

# ---------- сборка runtime из файлов fixtures (file://) ----------
$spec = @{
    PythonVersion = [string]$fix.python_version; PythonUrl = [string]$fix.python_url; PythonSha512 = [string]$fix.python_sha512
    SqliteVersion = [string]$fix.sqlite_version; SqliteUrl = [string]$fix.sqlite_url; SqliteZipSha256 = [string]$fix.sqlite_zip_sha256
    SqliteZipSha3 = [string]$fix.sqlite_zip_sha3; SqliteDllSha256 = [string]$fix.sqlite_dll_sha256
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
    $facts = Get-RuntimeFacts "$venv\Scripts\python.exe"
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

# T303-110: прежний «лишний» файл настроек убирается только с записью этой программы; чужие серверы и ключи, нечитаемые файлы
# и копии с чужими записями остаются. Вызывается настоящая функция из install.ps1.
function New-StrayCase([string]$Folder, [string]$Main, [hashtable]$Copies) {
    New-Item -ItemType Directory $Folder -Force | Out-Null
    $f = Join-Path $Folder "claude_desktop_config.json"
    [IO.File]::WriteAllText($f, $Main)
    foreach ($k in $Copies.Keys) { [IO.File]::WriteAllText("$f.bak-$k", $Copies[$k]) }
    return $f
}
$ours = '{"mcpServers":{"rus-transcriber":{"command":"x"}}}'
$other = '{"mcpServers":{"rus-transcriber":{"command":"x"},"notes":{"command":"y"}}}'
$f1 = New-StrayCase (Join-Path $base "stray1") $ours @{ a = $ours; b = $other; c = "не JSON"; d = '{"mcpServers":{}}'; e = '{"mcpServers":null}'; f = '{"mcpServers":{"rus-transcriber":{}, "x":{}}}' }
Remove-StrayClaudeConfig $f1 "rus-transcriber"
Check "stray: a file with only this program's entry is removed" (-not (Test-Path $f1))
Check "stray: its copies with only this program's entry are removed" (-not (Test-Path "$f1.bak-a"))
Check "stray: copies with other servers, empty or null mcpServers, or unreadable ones stay" ((Test-Path "$f1.bak-b") -and (Test-Path "$f1.bak-c") -and (Test-Path "$f1.bak-d") -and (Test-Path "$f1.bak-e") -and (Test-Path "$f1.bak-f"))
$f5 = New-StrayCase (Join-Path $base "stray5") '{"mcpServers":{}}' @{ a = $ours }
Remove-StrayClaudeConfig $f5 "rus-transcriber"
$f6 = New-StrayCase (Join-Path $base "stray6") '{"mcpServers":null}' @{ a = $ours }
Remove-StrayClaudeConfig $f6 "rus-transcriber"
Check "stray: a file with empty or null mcpServers stays with its copies (no entry of this program)" ((Test-Path $f5) -and (Test-Path "$f5.bak-a") -and (Test-Path $f6) -and (Test-Path "$f6.bak-a"))
$f7 = New-StrayCase (Join-Path $base "stray7") '{"mcpServers":{"Rus-Transcriber":{"command":"x"}}}' @{}
Remove-StrayClaudeConfig $f7 "rus-transcriber"
Check "stray: an entry of another name (even another letter case) is not this program's" (Test-Path $f7)
$f2 = New-StrayCase (Join-Path $base "stray2") $other @{ a = $ours }
Remove-StrayClaudeConfig $f2 "rus-transcriber"
Check "stray: a file with another server stays with its copies" ((Test-Path $f2) -and (Test-Path "$f2.bak-a") -and ([IO.File]::ReadAllText($f2) -eq $other))
$f3 = New-StrayCase (Join-Path $base "stray3") '{"mcpServers":{"rus-transcriber":{"command":"x"}},"theme":"dark"}' @{ a = $ours }
Remove-StrayClaudeConfig $f3 "rus-transcriber"
Check "stray: a file with another top-level key stays with its copies" ((Test-Path $f3) -and (Test-Path "$f3.bak-a"))
$f4 = New-StrayCase (Join-Path $base "stray4") "{ сломанный" @{ a = $ours }
Remove-StrayClaudeConfig $f4 "rus-transcriber"
Check "stray: an unreadable file stays with its copies" ((Test-Path $f4) -and (Test-Path "$f4.bak-a"))
Remove-StrayClaudeConfig (Join-Path $base "stray-none\claude_desktop_config.json") "rus-transcriber"
Check "stray: no file, nothing happens" $true

# T303-112: настоящий фрагмент шага 3 из install.ps1 (подготовка runtime, затем уборка файла настроек): отказ из-за чужого
# файла загрузок с другим хэшем не удаляет файл настроек и копии, успешная подготовка удаляет только запись этой программы.
$installText = [IO.File]::ReadAllText($Script, [Text.Encoding]::UTF8)
$bs = $installText.IndexOf('    Write-Host "  runtime: $runtimeDir'); $be = $installText.IndexOf('Step "4/11"')
Check "step 3 block found" ($bs -gt 0 -and $be -gt $bs)
$step3 = "if (`$true) {`n" + $installText.Substring($bs, $be - $bs)
function Invoke-Step3([hashtable]$Spec, [string]$Local, [string]$Program, [string]$Downloads) {
    $savedLocal = $env:LOCALAPPDATA; $env:LOCALAPPDATA = $Local
    function Fail($m) { throw "FAIL: $m" }
    $AcceptanceCopyOnly = $false; $Name = "rus-transcriber"; $RuntimeSpec = $Spec; $runtimeBuilt = $false
    $runtimeDir = Join-Path $Program "runtime"; $runtimeDownloads = $Downloads
    try { Invoke-Expression $step3; return "ok" } catch { return $_.Exception.Message } finally { $env:LOCALAPPDATA = $savedLocal }
}
$local1 = Join-Path $base "local1"; $cfg1 = New-StrayCase (Join-Path $local1 "Claude-Data") $ours @{ a = $ours; b = $other }
$dl4 = Join-Path $base "dl4"; New-Item -ItemType Directory $dl4 | Out-Null
$foreignPkg = Join-Path $dl4 "python.$($spec.PythonVersion).nupkg"; [IO.File]::WriteAllBytes($foreignPkg, [byte[]](4, 4, 4))
$out1 = Invoke-Step3 $spec $local1 (Join-Path $base "prog1") $dl4
Check "step 3: a foreign archive with another hash stops the installer" ($out1 -match "^FAIL:" -and $out1 -match "не заменяет")
Check "step 3: after that refusal the settings file and all its copies are still there" ((Test-Path $cfg1) -and (Test-Path "$cfg1.bak-a") -and (Test-Path "$cfg1.bak-b") -and ((Get-Item $foreignPkg).Length -eq 3))
$out2 = Invoke-Step3 $spec $local1 (Join-Path $base "prog2") (Join-Path $base "dl5")
Check "step 3: with a good archive the runtime is built" ($out2 -eq "ok" -and (Test-Path (Join-Path $base "prog2\runtime\python.exe")))
Check "step 3: then the file with only this program's entry and its same copy go, a copy with another server stays" (-not (Test-Path $cfg1) -and -not (Test-Path "$cfg1.bak-a") -and (Test-Path "$cfg1.bak-b"))

$results | Format-Table -AutoSize | Out-String -Width 200
if ($global:Diag) { $global:Diag }
if (Test-Path -LiteralPath $base) { Remove-Item -LiteralPath $base -Recurse -Force -ErrorAction SilentlyContinue }
if (Test-Path -LiteralPath $base) { "не удалось удалить временную папку: $base" }
$bad = @($results | Where-Object { -not $_.ok }).Count
"FAILED: $bad"
if ($bad) { exit 1 }
exit 0
