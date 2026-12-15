# Синтетическая проверка обновления install.ps1 (запускает tests/test_install_update.py).
# Помощники берутся из install.ps1 разбором кода; сценарии запуска останавливаются до шага 1
# или на нём (латинский путь не задан намеренно), поэтому pip, сеть и настоящие данные не затрагиваются.
param([string]$Script)
# как в install.ps1: сообщения git в stderr не должны прерывать проверку
$ErrorActionPreference = "Continue"
$results = @()
function Check($name, $cond) { $script:results += [pscustomobject]@{ test = $name; ok = [bool]$cond } }
function global:Get-CimInstance { param([string]$ClassName, [string]$Filter, $ErrorAction)
    if ($Filter) { return $null }
    return $global:FakeProcs }
$global:FakeProcs = @()

# временная папка на весь прогон; переменные окружения указывают внутрь неё
$base = Join-Path ([IO.Path]::GetTempPath()) ("upd-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory $base | Out-Null
$env:LOCALAPPDATA = Join-Path $base "local"; $env:APPDATA = Join-Path $base "roaming"; $env:USERPROFILE = $base
$env:TEMP = Join-Path $base "temp"; $env:TMP = $env:TEMP; $env:TMPDIR = $env:TEMP
foreach ($d in @($env:LOCALAPPDATA, $env:APPDATA, $env:TEMP)) { New-Item -ItemType Directory $d -Force | Out-Null }

# ---------- помощники из install.ps1 ----------
$tokens = $null; $errs = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Script, [ref]$tokens, [ref]$errs)
Check "installer parses" (-not $errs)
$wanted = @("Get-ProgramProcesses", "Split-ProgramProcesses", "Get-ServerVersion", "Get-SourceState",
            "Get-OnnxPlan", "Invoke-RerunHint")
$defs = @($ast.FindAll({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] }, $false) |
    Where-Object { $wanted -contains $_.Name })
Check "helpers found" ($defs.Count -eq $wanted.Count)
foreach ($d in $defs) { . ([scriptblock]::Create($d.Extent.Text)) }

# команда повтора после сбоя ffmpeg: папки программы и данных сохраняются, токена нет
$Target = "C:\Program Files\rt prog"; $DataDir = "D:\rt data"
$bound = [ordered]@{ Token = "hf_secret"; SkipClaudeConfig = [switch]$true; SkipSelfCheck = [switch]$true
                     Yes = [switch]$false; ExtraFiles = "Keep" }
$hint = Invoke-RerunHint $bound
Check "rerun: keeps target" ($hint.Contains('-Target "C:\Program Files\rt prog"'))
Check "rerun: keeps data dir" ($hint.Contains('-DataDir "D:\rt data"'))
Check "rerun: keeps given switches" ($hint.Contains(" -SkipClaudeConfig") -and $hint.Contains(" -SkipSelfCheck"))
Check "rerun: keeps given values" ($hint.Contains(' -ExtraFiles "Keep"'))
Check "rerun: no token" (-not $hint.Contains("hf_secret") -and -not $hint.Contains("-Token"))
Check "rerun: switch given as false is dropped" (-not $hint.Contains("-Yes"))
Check "rerun: nothing extra when not given" (-not (Invoke-RerunHint @{}).Contains("-Skip"))
Remove-Variable Target, DataDir, bound

# onnxruntime: переставлять только при необходимости
$p = Get-OnnxPlan @{ "onnxruntime-openvino" = "1.24.1" } "1.24.1"
Check "onnx: nothing to do when only openvino build" (-not $p.remove.Count -and -not $p.reinstall)
$p = Get-OnnxPlan @{ "onnxruntime" = "1.23.2"; "onnxruntime-openvino" = "1.24.1" } "1.24.1"
Check "onnx: plain build removed, openvino reinstalled" (($p.remove -join ",") -eq "onnxruntime" -and $p.reinstall)
$p = Get-OnnxPlan @{ "onnxruntime-directml" = "1.20.0" } "1.24.1"
Check "onnx: directml removed, openvino installed" (($p.remove -join ",") -eq "onnxruntime-directml" -and $p.reinstall)
$p = Get-OnnxPlan @{ "onnxruntime-openvino" = "1.23.0" } "1.24.1"
Check "onnx: wrong openvino version reinstalled" (-not $p.remove.Count -and $p.reinstall)

# процессы: задачи отделяются от сервера
$procRoot = 'C:\test\program'
$cases = @(
    @{ name = "neighbor b"; line = 'python C:\test\program-b\pip.py'; found = $false },
    @{ name = "neighbor old"; line = 'python C:\test\program-old'; found = $false },
    @{ name = "server"; line = 'python C:\test\program\server.py'; found = $true },
    @{ name = "quoted python"; line = '"C:\test\program\.venv\Scripts\python.exe"'; found = $true },
    @{ name = "path at end"; line = 'python C:\test\program'; found = $true },
    @{ name = "path in quotes"; line = 'python "C:\test\program" --option'; found = $true },
    @{ name = "space is a boundary"; line = 'python tool.py C:\test\program --option'; found = $true },
    @{ name = "tab is a boundary"; line = "python C:\test\program`t--option"; found = $true },
    @{ name = "forward slash and case"; line = 'python c:\TEST\PROGRAM/server.py'; found = $true },
    @{ name = "forward slashes"; line = 'python C:/test/program/server.py'; found = $true },
    @{ name = "forward slashes, neighbor"; line = 'python C:/test/program-b/pip.py'; found = $false },
    @{ name = "later valid occurrence"; line = 'python C:\test\program-old C:\test\program\server.py'; found = $true }
)
foreach ($case in $cases) {
    $global:FakeProcs = @([pscustomobject]@{ ProcessId = 99990; Name = "python.exe"; ExecutablePath = "C:\Python\python.exe"; CommandLine = $case.line })
    foreach ($root in @($procRoot, "$procRoot\", "$procRoot/")) {
        Check "processes: $($case.name), root $root" ((@(Get-ProgramProcesses $root).Count -gt 0) -eq $case.found)
    }
}
$global:FakeProcs = @([pscustomobject]@{ ProcessId = 99990; Name = "other.exe"; ExecutablePath = 'C:\test\program\app.exe'; CommandLine = '' })
Check "processes: executable with trailing root separator" (@(Get-ProgramProcesses "$procRoot\").Count -eq 1)
$global:FakeProcs = @()
$s = Split-ProgramProcesses @([pscustomobject]@{ Name = "python.exe"; CommandLine = "python C:\p\worker.py job" },
                              [pscustomobject]@{ Name = "python.exe"; CommandLine = "python C:\p\server.py" })
Check "processes: job and server split" ($s.jobs.Count -eq 1 -and $s.other.Count -eq 1)
$s = Split-ProgramProcesses $null
Check "processes: none running" ($s.jobs.Count -eq 0 -and $s.other.Count -eq 0)

# версия программы
$vdir = Join-Path $base "ver"; New-Item -ItemType Directory $vdir | Out-Null
Set-Content (Join-Path $vdir "server.py") 'VERSION = "2099.1.2.3"   # synthetic' -Encoding UTF8
Check "version: read" ((Get-ServerVersion $vdir) -eq "2099.1.2.3")
Check "version: missing" ((Get-ServerVersion (Join-Path $base "none")) -eq "")

# источник: Git-клон
$plain = Join-Path $base "plain"; New-Item -ItemType Directory $plain | Out-Null
$st = Get-SourceState $plain
Check "source: folder without git is accepted" (-not $st.git -and $st.reviewed)
$hasGit = [bool](Get-Command git -ErrorAction SilentlyContinue)
function GitQuiet([string]$repo) { & git -C $repo -c user.name=synthetic -c user.email=synthetic@example.invalid -c core.hooksPath= -c commit.gpgsign=false -c core.autocrlf=false @args 2>&1 | Out-Null }
function Copy-InstallSource([string]$destination) {
    $sourceRoot = Split-Path $Script -Parent
    foreach ($name in @("runtime-versions.json", "install-runtime.psm1", "requirements-lock-windows.txt", "models-lock.json")) {
        Copy-Item -LiteralPath (Join-Path $sourceRoot $name) -Destination $destination
    }
    Copy-Item -LiteralPath $Script -Destination (Join-Path $destination "install.ps1")
    Copy-Item -LiteralPath (Join-Path $vdir "server.py") -Destination $destination
}
function New-Repo([string]$name) {
    $r = Join-Path $base $name; New-Item -ItemType Directory $r | Out-Null
    & git init -q $r 2>&1 | Out-Null
    Copy-InstallSource $r
    GitQuiet $r add -A; GitQuiet $r commit -q -m synthetic
    GitQuiet $r update-ref refs/remotes/origin/main HEAD
    return $r
}
if ($hasGit) {
    $repo = New-Repo "repo"
    $st = Get-SourceState $repo
    Check "source: commit in origin/main is reviewed" ($st.git -and $st.onMain -and $st.reviewed -and $st.commit)
    Add-Content (Join-Path $repo "server.py") "# local change"
    $st = Get-SourceState $repo
    Check "source: uncommitted change is not reviewed" ($st.dirty.Count -eq 1 -and -not $st.reviewed)
    GitQuiet $repo commit -q -am local
    $st = Get-SourceState $repo
    Check "source: commit outside origin/main is not reviewed" (-not $st.onMain -and -not $st.reviewed)
    GitQuiet $repo tag v-synthetic
    $st = Get-SourceState $repo
    Check "source: tagged commit is reviewed" ($st.tag -eq "v-synthetic" -and $st.reviewed)
} else { Write-Output "git не найден: проверки клона пропущены" }

# ---------- запуск установщика (без терминала, как у ИИ-агента) ----------
function New-Install([string]$tag) {
    # нелатинская папка: если проверки перед обновлением пройдены, шаг 1 остановит установку
    $t = Join-Path $base "программа-$tag"; $dd = Join-Path $base "data-$tag"
    New-Item -ItemType Directory $t, $dd, (Join-Path $t "app") | Out-Null
    Set-Content (Join-Path $t "app\server.py") 'VERSION = "2000.1.1.1"' -Encoding UTF8
    Set-Content (Join-Path $t "app\core.py") "x"
    $passport = @{ schema = 1; layout = 1; target_dir = $t; data_dir = $dd } | ConvertTo-Json
    [IO.File]::WriteAllText((Join-Path $t "build-info.json"), $passport)
    return @{ t = $t; dd = $dd }
}
$src = Join-Path $base "src"; New-Item -ItemType Directory $src | Out-Null
Copy-InstallSource $src
function Run($inst, [string]$scriptPath, [string[]]$extra) {
    $a = @{ Target = $inst.t; DataDir = $inst.dd; SkipClaudeConfig = $true }
    foreach ($x in $extra) { $a[$x.TrimStart("-")] = $true }
    $o = "" | & $scriptPath @a *>&1 | Out-String
    return @{ code = $LASTEXITCODE; out = ($o -replace '\s+', '') }
}
function Untouched($inst) { ((Get-Content (Join-Path $inst.t "app\core.py") -Raw).Trim() -eq "x") -and -not (Test-Path (Join-Path $inst.t "install.ps1")) }

# Защита источника, рабочих копий и данных, пока ещё не было ни одной записи.
$guard = Join-Path $base "guard"
$repoParent = Join-Path $base "guard-repo"
New-Item -ItemType Directory -Path $guard, $repoParent | Out-Null
[IO.File]::WriteAllText((Join-Path $repoParent ".git"), "gitdir: synthetic")
$guardCases = @(
    @{ name = "target inside data"; t = (Join-Path $guard "data\program"); dd = (Join-Path $guard "data"); reason = "пересекаются" },
    @{ name = "data inside target"; t = (Join-Path $guard "program"); dd = (Join-Path $guard "program\data"); reason = "пересекаются" },
    @{ name = "target inside source"; t = (Join-Path $src "program"); dd = (Join-Path $guard "data"); reason = "отдельноотисточника" },
    @{ name = "data inside source"; t = (Join-Path $guard "program"); dd = (Join-Path $src "data"); reason = "отдельноотисточника" },
    @{ name = "target inside worktree"; t = (Join-Path $repoParent "program"); dd = (Join-Path $guard "data"); reason = "рабочаякопияразработкиGit" },
    @{ name = "data inside worktree"; t = (Join-Path $guard "program"); dd = (Join-Path $repoParent "data"); reason = "рабочаякопияразработкиGit" }
)
foreach ($case in $guardCases) {
    $r = Run $case (Join-Path $src "install.ps1") @()
    Check "guard: $($case.name) refused before creating directories" (
        $r.code -eq 1 -and $r.out -match $case.reason -and $r.out -notmatch "Проверкаместа" -and
        -not (Test-Path -LiteralPath $case.t) -and -not (Test-Path -LiteralPath $case.dd))
}

# J: идёт расшифровка — отказ до шага 1, даже с -AllowRunningServer
$i = New-Install "j"
$global:FakeProcs = @([pscustomobject]@{ ProcessId = 99998; Name = "python.exe"; ExecutablePath = "C:\Python\python.exe"; CommandLine = "python $($i.t)\worker.py job-1" })
$r = Run $i (Join-Path $src "install.ps1") @("-AllowRunningServer")
Check "J job running: exit 1" ($r.code -eq 1)
Check "J job running: stopped before step 1" ($r.out -match "Обновлениененачато:идётобработка" -and $r.out -notmatch "Проверкаместа")
Check "J job running: versions shown" ($r.out -match "2099\.1\.2\.3" -and $r.out -match "2000\.1\.1\.1")
Check "J target untouched" (Untouched $i)

# K: работает только сервер — без флага отказ с подсказкой
$i = New-Install "k"
$global:FakeProcs = @([pscustomobject]@{ ProcessId = 99997; Name = "python.exe"; ExecutablePath = "C:\Python\python.exe"; CommandLine = "python $($i.t)\server.py" })
$r = Run $i (Join-Path $src "install.ps1") @()
Check "K server running: exit 1 with hint" ($r.code -eq 1 -and $r.out -match "AllowRunningServer" -and $r.out -notmatch "Проверкаместа")
Check "K target untouched" (Untouched $i)

# L: работает только сервер, -AllowRunningServer — проверки пройдены, дальше шаг 1
$r = Run $i (Join-Path $src "install.ps1") @("-AllowRunningServer")
Check "L server flag cannot bypass safety" ($r.code -eq 1 -and $r.out -match "AllowRunningServer" -and $r.out -notmatch "Проверкаместа")
Check "L target untouched" (Untouched $i)
$global:FakeProcs = @()

# M: -Token вместе с -KeepSavedToken — отказ
$i = New-Install "m"
$o = "" | & (Join-Path $src "install.ps1") -Target $i.t -DataDir $i.dd -SkipClaudeConfig -Token "hf_synthetic" -KeepSavedToken *>&1 | Out-String
Check "M token and keep: exit 1" ($LASTEXITCODE -eq 1 -and ($o -replace '\s+', '') -match "-Tokenили-KeepSavedToken")

# N, O: непроверенный источник
if ($hasGit) {
    $dirty = New-Repo "dirty-src"; Add-Content (Join-Path $dirty "server.py") "# local change"
    $i = New-Install "n"
    $r = Run $i (Join-Path $dirty "install.ps1") @()
    Check "N unreviewed source: exit 1 before step 1" ($r.code -eq 1 -and $r.out -match "AllowUnreviewedSource" -and $r.out -notmatch "Проверкаместа")
    Check "N target untouched" (Untouched $i)
    $r = Run $i (Join-Path $dirty "install.ps1") @("-AllowUnreviewedSource")
    Check "O unreviewed source allowed: reaches step 1" ($r.out -match "Проверкаместа")
    if ($r.out -notmatch "Проверкаместа") { $global:Diag = "---- O: code=$($r.code) ----`n" + $r.out.Substring([Math]::Max(0, $r.out.Length - 1500)) }
    Check "O target untouched" (Untouched $i)
}

$results | Format-Table -AutoSize | Out-String -Width 200
if ($global:Diag) { $global:Diag }
# файлы .git только для чтения: Remove-Item -Force снимает этот признак (ссылок в этой папке нет)
if (Test-Path -LiteralPath $base) { Remove-Item -LiteralPath $base -Recurse -Force -ErrorAction SilentlyContinue }
if (Test-Path -LiteralPath $base) { "не удалось удалить временную папку: $base" }
$bad = @($results | Where-Object { -not $_.ok }).Count
"FAILED: $bad"
if ($bad) { exit 1 }
exit 0
