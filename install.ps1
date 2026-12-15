<#
Установка rus-transcriber для Intel Core Ultra / Windows 11.

  powershell -ExecutionPolicy Bypass -File .\install.ps1
      ставит в %LOCALAPPDATA%\rus-transcriber (личная папка, не синхронизируется с OneDrive)

  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Target D:\rus-transcriber
      ставит в другую папку и закрывает к ней доступ всем, кроме вас, SYSTEM и администраторов
      (нужно, если в имени пользователя Windows есть кириллица или мало места на C:)

  powershell -ExecutionPolicy Bypass -File .\install.ps1 -DataDir D:\rus-transcriber-data
      отдельная новая или пустая папка личных данных. При обновлении берётся путь из паспорта установки.

  Python: программа работает только на Python 3.13 с SQLite 3.54.1. Установщик сам кладёт их в
  <папка программы>\runtime (NuGet-пакет python и sqlite3.dll с sqlite.org, хэши закреплены в runtime-versions.json);
  системный Python не нужен и не меняется. Если .venv построена на другом Python, установщик отказывает
  до любых изменений: её переход выполняется отдельно.

  Обновление уже стоящей программы — тот же запуск из папки новой версии. Перед изменениями
  установщик показывает версии и коммит источника, проверяет, что программа не занята, и
  переключает проверенную app и запускает самопроверку.
      -Token hf_...          записать токен Hugging Face в настройки (прежний заменяется; не проверяется)
      -KeepSavedToken        оставить токен, сохранённый в настройках (так и без -Token)
      -AllowRunningServer    не разрешает переключать поставку при работающем сервере.
      -KeepStaleFiles        оставить файлы прежней поставки, отсутствующие в новой.
      -ExtraFiles Show|Keep  вывести или не выводить список сохраняемых файлов.
      -AllowUnreviewedSource ставить из клона с незакоммиченными изменениями или из коммита,
                             которого нет в origin/main и на котором нет тега
      -SkipSelfCheck         не запускать самопроверку в конце
      -EnvironmentFrom <папка>  при создании новой среды взять пакеты у готовой установки в этой папке (полный путь);
                             без флага — у установки в папке по умолчанию %LOCALAPPDATA%\rus-transcriber,
                             если там тот же Python с SQLite. Пакеты тогда не скачиваются; та установка только читается.
                             Состав донора сверяется с requirements-lock-windows.txt: заданный флагом донор
                             при несовпадении останавливает установку, а не подменяется скачиванием молча.
      -Wheelhouse <папка>    где лежит проверенный wheel пакета gigaam (файл и хэш — в models-lock.json);
                             без флага берётся переменная RUS_TRANSCRIBER_WHEELHOUSE, иначе путь из манифеста
      Код выхода 2 — программа опубликована, но не завершено подключение или самопроверка.

  powershell -ExecutionPolicy Bypass -File .\install.ps1 -AcceptanceCopyOnly -Target <sandbox>\program
      -DataDir <sandbox>\data -SkipClaudeConfig
      только копирование runtime-файлов для локальной приёмки; требует
      RUS_TRANSCRIBER_ACCEPTANCE_SANDBOX=1, а обе папки должны лежать внутри одной изолированной
      папки с файлом-меткой rus-transcriber-acceptance.sandbox (её создаёт тест приёмки во временной
      папке). Настоящие папки программы и данных, а также ссылки (junction/symlink) не принимаются.

  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
      сначала проверяет, что программа не работает, и показывает, что будет удалено;
      затем спрашивает подтверждение. Папка данных и похожие на пользовательские файлы сохраняются.
      Без вопросов (для ИИ-агента): -Yes. Папка данных и резервные копии сохраняются.
      Запись rus-transcriber снимается из настроек Claude вместе с токеном (резерв — без токена).

При обновлении установщик не меняет папку данных, базу записей и сохранённый токен. Установщик готовит пустую базу новой установки. rt.py db-init проверяет существующую базу.
#>
param(
    [string]$Target = "",
    [string]$DataDir = "",
    [string]$Token = "",
    [switch]$SkipClaudeConfig,
    [switch]$AcceptanceCopyOnly,
    [switch]$Uninstall,
    [switch]$Yes,
    [switch]$KeepSavedToken,
    [switch]$AllowRunningServer,
    [switch]$AllowUnreviewedSource,
    [switch]$SkipSelfCheck,
    [switch]$KeepStaleFiles,
    [string]$EnvironmentFrom = "",
    [string]$Wheelhouse = "",
    [string]$ExtraFiles = "Show"
)
$LaunchParameters = $PSBoundParameters     # для команды повтора: параметры запуска как их задал человек
$ErrorActionPreference = "Continue"
# Windows PowerShell 5.1: без этого ConvertTo-Json пишет массивы как {"value":[...],"Count":n}
Remove-TypeData System.Array -ErrorAction SilentlyContinue
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$Source = $PSScriptRoot
$Name = "rus-transcriber"

function Fail($msg) {
    Write-Host $msg -ForegroundColor Red
    exit 1
}
function Check($what) { if ($LASTEXITCODE -ne 0) { Fail "Ошибка на шаге: $what (код $LASTEXITCODE)" } }
function Check-Pip($what) {
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Если выше есть CERTIFICATE_VERIFY_FAILED / certificate has expired, см. инструкцию: $(Join-Path $Source 'docs\model-download-certificate.md')" -ForegroundColor Yellow
        if ($Target.Length -gt 80) {
            Write-Host "Если выше есть Errno 2 / No such file or directory, вероятная причина — длинный путь к папке программы ($($Target.Length) знаков): повторите с коротким -Target, например C:\rus-transcriber" -ForegroundColor Yellow
        }
        Fail "Ошибка установки пакета: $what (код $LASTEXITCODE)"
    }
}
function Step($n, $msg) { Write-Host "`n[$n] $msg" -ForegroundColor Cyan }
function Get-InstallFileHash([string]$path) {
    $stream = [IO.File]::OpenRead($path)
    $hash = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($hash.ComputeHash($stream))).Replace("-", "").ToLowerInvariant() }
    finally { $hash.Dispose(); $stream.Dispose() }
}
function HasNonAscii($s) { return $s -match '[^\x00-\x7F]' }
# Глубина самых длинных путей среды внутри папки программы (знаков от неё, вида "runtime\…" и ".venv\…"), с запасом:
# Dll — самая длинная .dll/.pyd: их загрузка ограничена 259 знаками (MAX_PATH) и при включённых длинных путях Windows;
# File — самый длинный файл вообще: без длинных путей (LongPathsEnabled) не создаётся и он.
# Замер 07.12.2026 (Python из NuGet, PyTorch 2.15): Dll 117 (.pyd sklearn в .venv), File 154 (файл PyTorch в .venv).
# При другой раскладке среды (другой источник Python, новые пакеты) пересчитать по установленной копии;
# tests/test_install_path_limit.py сверяет эти числа со средой, в которой запущен.
function Get-InstallPathDepth { return @{ Dll = 125; File = 170 } }
function Get-TargetPathLimit([bool]$LongPathsEnabled) {
    $depth = Get-InstallPathDepth
    $deepestInside = if ($LongPathsEnabled) { $depth.Dll } else { $depth.File }
    return 259 - 1 - $deepestInside
}
function WriteUtf8NoBom($path, $text) { [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding $false)) }

if ($AcceptanceCopyOnly) {
    if ($Uninstall) { Fail "-AcceptanceCopyOnly нельзя сочетать с -Uninstall." }
    if (-not $Target -or -not $DataDir -or -not $SkipClaudeConfig) {
        Fail "-AcceptanceCopyOnly требует явные -Target, -DataDir и -SkipClaudeConfig."
    }
    if ($env:RUS_TRANSCRIBER_ACCEPTANCE_SANDBOX -ne "1") {
        Fail "Для режима приёмки задайте RUS_TRANSCRIBER_ACCEPTANCE_SANDBOX=1."
    }
}
if ($Token -and $KeepSavedToken) { Fail "Укажите что-то одно: -Token или -KeepSavedToken." }
if ($ExtraFiles -notin @("Show", "Keep")) {
    Fail "Неизвестные файлы сохраняются. -ExtraFiles принимает Show или Keep."
}
# без терминала (ИИ-агент, перенаправленный ввод) вопросы Read-Host не задаются
$nonInteractive = [Console]::IsInputRedirected

# ---------- помощники обновления (без побочных эффектов; проверяются tests/install_update_harness.ps1) ----------
# Процессы программы из папки $root, кроме самого установщика и его родителей.
function Get-ProgramProcesses([string]$root) {
    $chain = @($PID)
    $cur = Get-CimInstance Win32_Process -Filter "ProcessId=$PID" -ErrorAction SilentlyContinue
    while ($cur -and $cur.ParentProcessId -and $chain.Count -lt 10) {
        $chain += [int]$cur.ParentProcessId
        $cur = Get-CimInstance Win32_Process -Filter "ProcessId=$($cur.ParentProcessId)" -ErrorAction SilentlyContinue
    }
    # Прямые слэши приводятся к \; после корня — разделитель, кавычка, пробел или конец строки.
    # Пробел — тоже граница: лишний отказ из-за соседней папки с пробелом лучше пропущенного процесса.
    $root = $root.Replace('/', '\').TrimEnd('\')
    $prefix = $root + [IO.Path]::DirectorySeparatorChar
    $commandPath = [regex]::Escape($root) + '(?=[\\"''\s]|$)'
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        ($chain -notcontains [int]$_.ProcessId) -and (
            ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) -or
            ($_.Name -match '^(python|pythonw|opencode)' -and $_.CommandLine -and
             $_.CommandLine.Replace('/', '\') -match $commandPath))
    })
}
# Делит процессы программы на задачи (расшифровка, обучение голосов, тест скорости) и остальное (сервер и др.).
function Split-ProgramProcesses($procs) {
    $jobs = @(); $other = @()
    foreach ($p in @($procs)) {
        if (-not $p) { continue }      # пустой результат PowerShell передаёт как $null
        if ($p.CommandLine -and $p.CommandLine -match '(worker|bench)\.py') { $jobs += $p } else { $other += $p }
    }
    return @{ jobs = $jobs; other = $other }
}
# Версия программы (VERSION в server.py) в папке $dir или пустая строка.
function Get-ServerVersion([string]$dir) {
    $f = Join-Path $dir "server.py"
    if (-not (Test-Path -LiteralPath $f)) { return "" }
    $m = Select-String -LiteralPath $f -Pattern '^VERSION\s*=\s*"([^"]+)"' -Encoding UTF8 | Select-Object -First 1
    if ($m) { return $m.Matches[0].Groups[1].Value }
    return ""
}
# Состояние источника установки: Git-клон или папка без Git. Сеть не используется:
# сравнение с origin/main — по последнему git fetch.
function Get-SourceState([string]$dir) {
    $s = [ordered]@{ git = $false; gitTool = $false; commit = ""; branch = ""; dirty = @(); tag = ""; onMain = $false; reviewed = $true }
    if (-not (Test-Path -LiteralPath (Join-Path $dir ".git"))) { return $s }
    $s.git = $true
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { $s.reviewed = $false; return $s }
    $s.gitTool = $true
    $s.commit = [string](& git -C $dir rev-parse --short HEAD 2>$null)
    $s.branch = [string](& git -C $dir rev-parse --abbrev-ref HEAD 2>$null)
    $s.dirty = @(& git -C $dir status --porcelain 2>$null | Where-Object { $_ })
    $s.tag = [string](& git -C $dir describe --tags --exact-match HEAD 2>$null)
    & git -C $dir merge-base --is-ancestor HEAD origin/main 2>$null
    $s.onMain = ($LASTEXITCODE -eq 0)
    $s.reviewed = ($s.commit -and -not $s.dirty.Count -and ($s.onMain -or $s.tag))
    return $s
}
# Что сделать с onnxruntime по установленным версиям: обычные сборки (onnxruntime, -directml, -gpu)
# и onnxruntime-openvino дают один модуль; переставлять сборку с OpenVINO — только если нужно.
function Get-OnnxPlan($versions, [string]$wanted) {
    $remove = @(@("onnxruntime", "onnxruntime-directml", "onnxruntime-gpu") | Where-Object { $versions[$_] })
    # удаление обычной сборки стирает общий модуль — после него сборку с OpenVINO ставим заново
    $reinstall = ($remove.Count -gt 0) -or ($versions["onnxruntime-openvino"] -ne $wanted)
    return @{ remove = $remove; reinstall = $reinstall }
}
# Замок операции установки и удаления. DeleteOnClose снимает его при любом завершении процесса; после отключения
# питания файл остаётся, но открытым его никто не держит, и он берётся снова. Не открывается — идёт другая операция.
function Open-InstallLock([string]$Dir) {
    $path = Join-Path $Dir ".install.lock"
    if ([IO.File]::Exists($path) -and ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Замок $path — ссылка (junction/symlink). Установщик через неё не пишет."
    }
    try {
        return [IO.FileStream]::new($path, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::Write,
            [IO.FileShare]::None, 4096, [IO.FileOptions]::DeleteOnClose)
    } catch [IO.IOException] { throw "Другая операция установки использует папку $Dir." }
}
# Код 3 у buildinfo.py и install_layout.py: прерванную установку продолжает только поставка, с которой она начата.
function Fail-ChangedDelivery {
    $commit = [string]$layoutRecord.source_commit
    $back = if ($commit) { "на коммит $commit (git checkout $commit)" } else { "к прежнему состоянию" }
    Fail ("Поставка в $Source изменилась после начала прерванной установки (например, после git pull). " +
          "Верните её $back и запустите установку снова: начатую операцию продолжает только та же поставка. " +
          "Запись операции сохранена в папке программы.")
}
function Show-FileList([string[]]$names, [switch]$All) {
    $shown = @($names)
    if (-not $All) { $shown = @($names | Select-Object -First 20) }
    foreach ($n in $shown) { Write-Host "    $n" -ForegroundColor Yellow }
    if ($shown.Count -lt @($names).Count) { Write-Host "    и ещё $(@($names).Count - $shown.Count)" -ForegroundColor Yellow }
}
# Копирование с учётом ошибок: после любой неудачи удалять файлы нельзя (смесь версий не должна ещё и терять файлы).
$script:CopyFailed = $false
$script:InstallProblems = @()

function Update-SessionPath {
    $current = $env:PATH
    $existing = @($current -split ";" | Where-Object { $_ })
    $extra = @()
    foreach ($scope in @("Machine", "User")) {
        $p = [Environment]::GetEnvironmentVariable("Path", $scope)
        if ($p) { $extra += ($p -split ";" | Where-Object { $_.Trim() } | ForEach-Object { $_.Trim() }) }
    }
    $links = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links"
    if (Test-Path $links) { $extra += $links }
    foreach ($x in $extra) {
        if ($existing -notcontains $x) { $current = $current.TrimEnd(";") + ";" + $x; $existing += $x }
    }
    $env:PATH = $current
}
function Invoke-RerunHint($bound = $LaunchParameters) {
    # повтор с параметрами запуска; -Target и -DataDir — уже выбранные папки (без -DataDir чистая установка
    # при повторе откажет); токен не выводится
    $line = "  powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Target `"$Target`" -DataDir `"$DataDir`""
    foreach ($name in $bound.Keys) {
        if (@("Target", "DataDir", "Token") -contains $name) { continue }
        $value = $bound[$name]
        if ($value -is [switch]) { if ($value) { $line += " -$name" } }
        else { $line += " -$name `"$value`"" }
    }
    return $line
}

# ---------- где лежит конфиг приложения ИИ-агента (обычная установка или из Microsoft Store) ----------
function Find-ClaudeConfig {
    # Claude Desktop из Microsoft Store (с версии ~3.1623) читает настройки из
    #   %LOCALAPPDATA%\Claude-Data\claude_<id>\claude_desktop_config.json
    # Обычная установка — из %APPDATA%\Claude\claude_desktop_config.json. За одну операцию выбирается один файл.
    $result = @()
    $dataRoot = Join-Path $env:LOCALAPPDATA "Claude-Data"
    $msix = Get-ChildItem $dataRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^claude_[a-z0-9]+$' }
    foreach ($d in $msix) { $result += (Join-Path $d.FullName "claude_desktop_config.json") }
    $std = Join-Path $env:APPDATA "Claude\claude_desktop_config.json"
    if ((Test-Path $std) -or -not $result) { $result += $std }
    return @($result | Select-Object -Unique)
}

function Select-ClaudeConfig {
    $choices = @(Find-ClaudeConfig)
    if ($choices.Count -eq 1) { return $choices[0] }
    if ($nonInteractive) {
        Write-Host "Подключение Claude пропущено: найдено несколько файлов настроек."
        return
    }
    for ($i = 0; $i -lt $choices.Count; $i++) {
        Write-Host ("  {0}. {1}" -f ($i + 1), $choices[$i])
    }
    $selection = 0
    $answer = Read-Host "Выберите один файл настроек Claude или нажмите Enter, чтобы пропустить"
    if ([int]::TryParse($answer, [ref]$selection) -and $selection -ge 1 -and $selection -le $choices.Count) {
        return $choices[$selection - 1]
    }
}
function Get-CanonicalInstallPath([string]$Path) {
    $ErrorActionPreference = "Stop"
    # Только полный путь «буква:\…». «D:папка» Windows читает от текущей папки диска D:, «папка» — от текущей папки
    # оболочки: Git Bash съедает обратные слэши, и D:\lab\x\prog без этой проверки становился папкой D:\labxprog.
    if ($Path -notmatch '^[A-Za-z]:[\\/]') {
        throw "Укажите полный путь с буквой диска и «\» после неё, например D:\rus-transcriber: $Path. Ничего не изменено."
    }
    $resolved = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
    if ($resolved -notmatch '^[A-Za-z]:\\[^\\]' -or $resolved.Substring(3) -match '[:*?"<>|\x00-\x1f]') {
        throw "Укажите отдельную папку на локальном диске Windows: $Path."
    }
    $resolved = [IO.Path]::GetFullPath($resolved).TrimEnd("\")
    $drive = [IO.Path]::GetPathRoot($resolved)
    if (-not $drive -or $resolved -eq $drive.TrimEnd("\") -or
        [IO.DriveInfo]::new($drive).DriveType -ne [IO.DriveType]::Fixed) {
        throw "Папка должна находиться на локальном несъёмном диске: $Path."
    }
    if ($null -eq ("RusTranscriberInstall.WindowsPaths" -as [type])) {
        Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
using System.Text;
namespace RusTranscriberInstall {
    public static class WindowsPaths {
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern uint GetLongPathName(string path, StringBuilder name, uint size);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern uint QueryDosDevice(string device, StringBuilder target, int size);
    }
}
"@
    }
    $device = [Text.StringBuilder]::new(32768)
    $length = [RusTranscriberInstall.WindowsPaths]::QueryDosDevice($drive.TrimEnd("\"), $device, $device.Capacity)
    if (-not $length -or $device.ToString().StartsWith('\??\')) {
        throw "Буква диска перенаправлена. Укажите фактический путь: $Path."
    }

    $existing = $drive
    $missing = $false
    foreach ($part in $resolved.Substring($drive.Length).Split("\")) {
        if (-not $part -or $part -match '[. ]$' -or
            ($part -split '\.', 2)[0] -match '^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$') {
            throw "Недопустимый компонент пути: $Path."
        }
        $candidate = Join-Path $existing $part
        if (-not $missing) {
            try { $attr = [IO.File]::GetAttributes($candidate) }
            catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] { $missing = $true }
            if (-not $missing) {
                if (($attr -band [IO.FileAttributes]::ReparsePoint) -or -not ($attr -band [IO.FileAttributes]::Directory)) {
                    throw "Путь не является обычной папкой или проходит через ссылку: $candidate."
                }
                $longName = [Text.StringBuilder]::new(32768)
                $size = [RusTranscriberInstall.WindowsPaths]::GetLongPathName($candidate, $longName, $longName.Capacity)
                if (-not $size -or $size -ge $longName.Capacity) { throw "Не удалось проверить фактический путь: $candidate." }
                $candidate = $longName.ToString()
            }
        }
        $existing = $candidate
    }
    return $existing
}

function Find-BoundInstallTarget {
    $choices = foreach ($config in (Find-ClaudeConfig)) {
        if (-not (Test-Path -LiteralPath $config -PathType Leaf)) { continue }
        try {
            $entry = (Get-Content -LiteralPath $config -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop).mcpServers.$Name
            if (@($entry.args).Count -ne 1 -or $entry.args[0] -notmatch '[\\/]app[\\/]server\.py$') { continue }
            $program = Get-CanonicalInstallPath (Split-Path (Split-Path $entry.args[0] -Parent) -Parent)
            if ($entry.command -ine (Join-Path $program ".venv\Scripts\python.exe")) { continue }
            $saved = Join-Path $program "build-info.json"
            if (-not (Test-Path -LiteralPath $saved -PathType Leaf)) { continue }
            $item = Get-Item -LiteralPath $saved -Force -ErrorAction Stop
            if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -gt 2000000) { continue }
            $info = Get-Content -LiteralPath $saved -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
            if ($info.schema -eq 1 -and $info.layout -eq 1 -and $info.target_dir -ieq $program) { $program }
        } catch { continue }
    }
    $targets = @($choices | Select-Object -Unique)
    if ($targets.Count -gt 1) { Fail "Найдено несколько установок. Выберите папку через -Target." }
    if ($targets.Count -eq 1) { return $targets[0] }
}

# ---------- поиск существующей установки ----------
try { $Source = Get-CanonicalInstallPath $Source }
catch { Fail $_.Exception.Message }
if (-not $Target) {
    if ($Uninstall -and (Test-Path -LiteralPath (Join-Path $Source "build-info.json"))) {
        $Target = $Source
    } else {
        $Target = Find-BoundInstallTarget
        if (-not $Target) { $Target = Join-Path $env:LOCALAPPDATA $Name }
    }
}
try { $Target = Get-CanonicalInstallPath $Target }
catch { Fail $_.Exception.Message }
# Откуда можно взять пакеты для новой среды вместо скачивания (только чтение; годность проверяется на шаге 5)
if ($EnvironmentFrom) {
    try { $donorCandidates = @(Get-CanonicalInstallPath $EnvironmentFrom) }
    catch { Fail $_.Exception.Message }
} else { $donorCandidates = @(Join-Path $env:LOCALAPPDATA $Name) }
# До любой записи, замка и восстановления прерванной установки: на слишком длинном пути pip падает
# (без длинных путей Windows) или библиотеки потом не загружаются (с ними). Удаление программы не ограничено.
if (-not $Uninstall -and -not $AcceptanceCopyOnly) {
    $longPaths = (Get-ItemProperty -LiteralPath "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled -eq 1
    $pathLimit = Get-TargetPathLimit $longPaths
    if ($Target.Length -gt $pathLimit) {
        Fail ("Путь к папке программы слишком длинный: $($Target.Length) знаков, можно не больше $pathLimit.`n" +
              "Иначе библиотеки программы внутри неё получат пути длиннее 259 знаков, и Windows их не загрузит. Ничего не изменено.`n" +
              "Выберите путь короче, например:  .\install.ps1 -Target C:\rus-transcriber")
    }
}
$AppDir = Join-Path $Target "app"
$passportPath = Join-Path $Target "build-info.json"
$operationPath = Join-Path $Target "install-operation.json"
$layoutRecord = $null
foreach ($candidate in @($operationPath, $passportPath)) {
    if (-not (Test-Path -LiteralPath $candidate)) { continue }
    try {
        $item = Get-Item -LiteralPath $candidate -Force -ErrorAction Stop
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -gt $(if ($candidate -eq $operationPath) { 32000000 } else { 2000000 })) {
            throw "Файл метаданных непригоден: $candidate."
        }
        $record = Get-Content -LiteralPath $candidate -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ($record.schema -ne 1 -or $record.target_dir -ine $Target -or
            ($candidate -eq $operationPath -and $record.action -cnotin @("prepare-app", "switch-app", "uninstall")) -or
            ($candidate -eq $passportPath -and $record.layout -ne 1) -or
            -not $record.data_dir -or -not [IO.Path]::IsPathRooted([string]$record.data_dir)) {
            throw "Файл метаданных не соответствует папке программы: $candidate."
        }
        $layoutRecord = $record
        break
    } catch { Fail $_.Exception.Message }
}
if ($layoutRecord) {
    if ($DataDir) {
        try { $resolvedData = Get-CanonicalInstallPath $DataDir }
        catch { Fail $_.Exception.Message }
        if ($resolvedData -ine [string]$layoutRecord.data_dir) {
            Fail "Папка данных $resolvedData расходится с привязкой установки $($layoutRecord.data_dir)."
        }
    }
    $DataDir = [string]$layoutRecord.data_dir
} elseif (-not $DataDir) {
    if (-not $Uninstall) { Fail "Для чистой установки укажите отдельную новую или пустую папку через -DataDir." }
    $DataDir = Join-Path $env:APPDATA "$Name-data"
}
try { $DataDir = Get-CanonicalInstallPath $DataDir }
catch { Fail $_.Exception.Message }
function Test-Inside([string]$path, [string]$root) {
    return $path.StartsWith($root.TrimEnd("\") + "\", [StringComparison]::OrdinalIgnoreCase)
}
function Test-Overlap([string]$a, [string]$b) {
    return ($a -ieq $b) -or (Test-Inside $a $b) -or (Test-Inside $b $a)
}
if (Test-Overlap $Target $DataDir) {
    Fail "Папки программы и данных пересекаются: $Target и $DataDir. Укажите раздельные папки."
}
if (-not $Uninstall) {
    if ($Source -ieq $Target -and $layoutRecord) {
        Fail "Установленная копия поддерживает только удаление. Для обновления запустите install.ps1 из проверенной поставки."
    }
    if ((Test-Overlap $Source $Target) -or (Test-Overlap $Source $DataDir)) {
        Fail "Папки программы и данных должны находиться отдельно от источника установки: $Source."
    }
    foreach ($path in @($Target, $DataDir)) {
        $current = $path
        while ($current) {
            if (Test-Path -LiteralPath (Join-Path $current ".git")) {
                Fail "Путь $path находится в $current. Это рабочая копия разработки Git (найден .git). Укажите папку вне рабочей копии."
            }
            $parent = Split-Path $current -Parent
            if ($parent -eq $current) { break }
            $current = $parent
        }
    }
}
if ($AcceptanceCopyOnly) {
    # Режим приёмки работает только в изолированной папке, помеченной файлом-меткой. Фиксированного
    # пути нет: такая папка создаётся во временной папке на любом компьютере (тест, self_check, CI).
    $markerName = "rus-transcriber-acceptance.sandbox"
    $Target = [IO.Path]::GetFullPath($Target).TrimEnd("\")
    $DataDir = [IO.Path]::GetFullPath($DataDir).TrimEnd("\")
    # ближайшая родительская папка Target, в которой лежит метка
    $sandboxRoot = $null
    $dir = Split-Path $Target -Parent
    while ($dir) {
        if (Test-Path -LiteralPath (Join-Path $dir $markerName)) { $sandboxRoot = $dir.TrimEnd("\"); break }
        $parent = Split-Path $dir -Parent
        if (-not $parent -or $parent -eq $dir) { break }
        $dir = $parent
    }
    if (-not $sandboxRoot) {
        Fail "-AcceptanceCopyOnly разрешён только внутри изолированной папки с файлом-меткой $markerName (её создаёт тест приёмки)."
    }
    $markerItem = Get-Item -LiteralPath (Join-Path $sandboxRoot $markerName) -Force
    if ($markerItem.PSIsContainer -or ($markerItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Fail "Метка $markerName должна быть обычным файлом: $($markerItem.FullName)"
    }
    if (-not (Test-Inside $DataDir $sandboxRoot)) {
        Fail "-AcceptanceCopyOnly: папка данных должна лежать в той же изолированной папке ($sandboxRoot)."
    }
    # ни одна существующая папка на пути от метки до Target и DataDir не может быть ссылкой:
    # иначе копирование ушло бы за пределы изолированной папки
    foreach ($path in @($Target, $DataDir)) {
        $cur = $path
        while ($true) {
            if (Test-Path -LiteralPath $cur) {
                if ((Get-Item -LiteralPath $cur -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                    Fail "-AcceptanceCopyOnly не принимает ссылки/reparse-папки: $cur"
                }
            }
            if ($cur -ieq $sandboxRoot) { break }
            $cur = Split-Path $cur -Parent
        }
    }
    # настоящая установка и данные не годятся для приёмки, даже если рядом оказалась метка
    $protected = @((Join-Path $env:LOCALAPPDATA $Name), (Join-Path $env:APPDATA "$Name-data"), $Source)
    foreach ($cp in (Find-ClaudeConfig)) {
        if (Test-Path $cp) {
            try {
                $srv = (Get-Content $cp -Raw -Encoding UTF8 | ConvertFrom-Json).mcpServers.$Name
                if ($srv -and $srv.args) { $protected += (Split-Path ([string]$srv.args[0])) }
                if ($srv -and $srv.env -and $srv.env.RUS_TRANSCRIBER_DATA) { $protected += [string]$srv.env.RUS_TRANSCRIBER_DATA }
            } catch { }
        }
    }
    foreach ($p in $protected) {
        if (-not $p) { continue }
        $full = [IO.Path]::GetFullPath($p).TrimEnd("\")
        foreach ($path in @($Target, $DataDir)) {
            if (Test-Overlap $path $full) { Fail "-AcceptanceCopyOnly не работает с настоящей папкой программы, данных или исходников: $full" }
        }
    }
    foreach ($bad in @(".git", ".venv")) {
        if (Test-Path -LiteralPath (Join-Path $Target $bad)) { Fail "-AcceptanceCopyOnly: в $Target уже есть $bad — это не изолированная папка приёмки." }
    }
}

function Write-InstallOperation([string]$path, $record, [switch]$Replace) {
    $ErrorActionPreference = "Stop"
    $dest = if ($Replace) { "$path.$([Guid]::NewGuid().ToString('N')).tmp" } else { $path }
    $stream = [IO.File]::Open($dest, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read)
    try {
        try {
            $bytes = [Text.Encoding]::UTF8.GetBytes(($record | ConvertTo-Json -Compress -Depth 8))
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        if ($Replace) {
            Assert-NoInstallLinks $path
            [IO.File]::Replace($dest, $path, [NullString]::Value)
        }
    } finally { if ($Replace) { [IO.File]::Delete($dest) } }
}

# Опустевшие папки снизу вверх, без захода в ссылки; в app — и байт-код Python (__pycache__): сервер работает без -B.
function Remove-EmptyInstallFolders([string]$Dir, [bool]$Bytecode) {
    if (-not [IO.Directory]::Exists($Dir) -or ([IO.File]::GetAttributes($Dir) -band [IO.FileAttributes]::ReparsePoint)) { return }
    foreach ($child in [IO.Directory]::GetDirectories($Dir)) { Remove-EmptyInstallFolders $child $Bytecode }
    if ($Bytecode -and [IO.Path]::GetFileName($Dir) -ceq "__pycache__") {
        foreach ($file in [IO.Directory]::GetFiles($Dir)) {
            if ($file -match '\.py[co]$' -and -not ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint)) {
                [IO.File]::Delete($file)
            }
        }
    }
    try { [IO.Directory]::Delete($Dir, $false) } catch [IO.IOException] { } catch [UnauthorizedAccessException] { }
}

function Complete-VerifiedRemoval($record) {
    # Паспорт частного Python пишет install.ps1 после сборки, в перечень среды он не входит: убирается по подписи.
    $runtimeInfo = Join-Path $Target "runtime\runtime-info.json"
    try {
        Assert-NoInstallLinks $runtimeInfo
        if ((Test-Path -LiteralPath $runtimeInfo -PathType Leaf) -and
            (Get-Content -LiteralPath $runtimeInfo -Raw -Encoding UTF8 | ConvertFrom-Json).by -ceq "install.ps1") {
            Remove-Item -LiteralPath $runtimeInfo -ErrorAction Stop
        }
    } catch { }
    foreach ($folder in @("app", "runtime", ".venv", "cache")) {
        Remove-EmptyInstallFolders (Join-Path $Target $folder) ($folder -ceq "app")
    }
    Assert-NoInstallLinks $passportPath
    if (Test-Path -LiteralPath $passportPath -PathType Leaf) {
        if ((Get-InstallFileHash $passportPath) -cne $record.metadata."build-info.json") {
            throw "Паспорт изменился во время удаления."
        }
        $passport = Get-Content -LiteralPath $passportPath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ($passport.schema -ne 1 -or $passport.layout -ne 1 -or $passport.target_dir -ine $Target -or
            $passport.data_dir -ine $record.data_dir) {
            throw "Некорректный паспорт при завершении удаления."
        }
        foreach ($entry in @($record.metadata.PSObject.Properties)) {
            if ($entry.Name -ceq "build-info.json") { continue }
            if ($entry.Name -ceq "environment-files.json") { $expected = $passport.environment_inventory_sha256 }
            elseif ($entry.Name -cin @("install.ps1", "install-runtime.psm1", "runtime-versions.json", "requirements-lock-windows.txt", "models-lock.json")) {
                $expected = $passport.files.PSObject.Properties[$entry.Name].Value
            } else { throw "Непредусмотренный файл завершения удаления." }
            if ($entry.Value -cnotmatch '^[0-9a-f]{64}$' -or $entry.Value -cne $expected) {
                throw "Файл завершения не совпадает с паспортом."
            }
            $path = Join-Path $Target $entry.Name
            if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
            try { Assert-NoInstallLinks $path } catch { continue }
            if ((Get-InstallFileHash $path) -ceq $entry.Value) {
                Remove-Item -LiteralPath $path -ErrorAction Stop
            }
        }
        Remove-Item -LiteralPath $passportPath -ErrorAction Stop
    }
    Remove-Item -LiteralPath $operationPath -ErrorAction Stop
}

function Remove-VerifiedInstallation($record) {
    $ErrorActionPreference = "Stop"
    if ($record.phase -ceq "finalize") { Complete-VerifiedRemoval $record; return }
    if ((Get-InstallFileHash $passportPath) -cne $record.manifest_sha256) {
        throw "Паспорт установки изменился. Удаление остановлено."
    }
    $passport = Get-Content -LiteralPath $passportPath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
    $environmentPath = Join-Path $Target "environment-files.json"
    $environment = $null
    if ($passport.environment_inventory_sha256) {
        Assert-NoInstallLinks $environmentPath
        if ((Get-InstallFileHash $environmentPath) -cne $passport.environment_inventory_sha256) {
            throw "Перечень частной среды изменился. Удаление остановлено."
        }
        $environment = Get-Content -LiteralPath $environmentPath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ($environment.schema -ne 1 -or -not $environment.files) { throw "Повреждён перечень частной среды." }
    }

    $records = @($record.files.PSObject.Properties)
    $metadata = @{ "build-info.json" = $record.manifest_sha256 }
    if ($environment) { $metadata["environment-files.json"] = $passport.environment_inventory_sha256 }
    foreach ($entry in $records) {
        $name = $entry.Name
        $parts = $name.Split("/")
        if ($name -match '[\\:*?"<>|\x00-\x1f]' -or @($parts | Where-Object { -not $_ -or $_ -match '[. ]$' }).Count) {
            throw "Небезопасный путь в перечне удаления."
        }
        $known = $null
        if ($parts.Length -eq 1 -and $name -cin @("install.ps1", "install-runtime.psm1", "runtime-versions.json", "requirements-lock-windows.txt", "models-lock.json")) {
            $known = $passport.files.PSObject.Properties[$name]
        } elseif ($parts.Length -gt 1 -and $parts[0] -ceq "app") {
            $known = $passport.files.PSObject.Properties[$name.Substring(4)]
        } elseif ($environment -and (($parts.Length -gt 1 -and $parts[0] -cin @("runtime", ".venv")) -or
                ($parts.Length -gt 2 -and $parts[0] -ceq "cache" -and $parts[1] -cin @("pip", "runtime-dl")))) {
            $known = $environment.files.PSObject.Properties[$name]
        }
        if (-not $known -or $entry.Value -cnotmatch '^[0-9a-f]{64}$' -or $entry.Value -cne $known.Value) {
            throw "Файл из перечня удаления отсутствует в проверенном составе: $name."
        }
    }
    # Папка проверяется на ссылки один раз; опустевшие папки убирает Complete-VerifiedRemoval одним проходом.
    # Хэш сверяется только у app и корневых файлов; .venv, runtime и cache — файлы установщика, удаляются по перечню.
    $folders = @{}
    $done = 0; $removed = 0
    $total = @($records | Where-Object { $_.Name.Contains("/") }).Count
    foreach ($entry in $records) {
        if (-not $entry.Name.Contains("/")) { $metadata[$entry.Name] = $entry.Value; continue }
        if ((++$done % 5000) -eq 0) { Write-Host "  обработано файлов: $done из $total" }
        $path = Join-Path $Target ($entry.Name.Replace("/", "\"))
        $parent = [IO.Path]::GetDirectoryName($path)
        if (-not $folders.ContainsKey($parent)) {
            $folders[$parent] = $true
            try { Assert-NoInstallLinks $parent } catch { $folders[$parent] = $false }
        }
        if (-not $folders[$parent] -or -not [IO.File]::Exists($path) -or
            ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint)) { continue }
        if ($entry.Name -cmatch '^app/' -and (Get-InstallFileHash $path) -cne $entry.Value) { continue }
        [IO.File]::Delete($path)
        $removed++
    }
    Write-Host "  удалено файлов: $removed; изменённые и отсутствующие оставлены как есть: $($done - $removed)"
    $finalize = [pscustomobject]@{
        schema = 1; action = "uninstall"; phase = "finalize"
        target_dir = $Target; data_dir = $record.data_dir; metadata = [pscustomobject]$metadata
    }
    Write-InstallOperation $operationPath $finalize -Replace
    Complete-VerifiedRemoval $finalize
}

# ================================ УДАЛЕНИЕ ================================
if ($Uninstall) {
    if (-not $layoutRecord) { Fail "В $Target нет паспорта установки. Удаление не начато." }
    if ($layoutRecord.action -and $layoutRecord.action -cne "uninstall") {
        Fail "Сначала завершите прерванную установку."
    }
    $runtime = Join-Path $Target "runtime\python.exe"
    $uninstallSource = if (Test-Path -LiteralPath (Join-Path $Source "install_layout.py") -PathType Leaf) { $Source } else { $AppDir }
    $tool = Join-Path $uninstallSource "install_layout.py"
    $lock = $null
    try {
        $moduleRoot = if ($uninstallSource -eq $AppDir) { $Target } else { $Source }
        $module = Join-Path $moduleRoot "install-runtime.psm1"
        if ($layoutRecord.phase -ceq "finalize" -and -not (Test-Path -LiteralPath $module -PathType Leaf)) {
            function Assert-RemovalPathLinks([string]$Path) {
                while ($Path) {
                    if ((Test-Path -LiteralPath $Path) -and ((Get-Item -LiteralPath $Path -Force -ErrorAction Stop).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                        throw "Путь является ссылкой: $Path."
                    }
                    $Path = Split-Path $Path -Parent
                }
            }
            Set-Alias -Name Assert-NoInstallLinks -Value Assert-RemovalPathLinks -Scope Local
        } else {
            Import-Module $module -ErrorAction Stop
        }
        Assert-NoInstallLinks $Target
        Assert-NoInstallLinks $DataDir
        $item = $Target
        while ($item) {
            if (Test-Path -LiteralPath (Join-Path $item ".git")) { throw "Цель находится в рабочей копии Git." }
            $item = Split-Path $item -Parent
        }
        if (@(Get-ProgramProcesses $Target).Count) { throw "Закройте программу перед удалением." }
        $lock = Open-InstallLock $Target
        if ($layoutRecord.action -eq "uninstall") {
            $removeRecord = $layoutRecord
        } else {
            $spec = Read-RuntimeSpec (Join-Path $Target "runtime-versions.json")
            if (-not (Test-RuntimeOk (Join-Path $Target "runtime") $spec $runtime)) {
                throw "Частный Python установки не прошёл проверку."
            }
            if ($uninstallSource -eq $AppDir) {
                Assert-NoInstallLinks $tool
                if ((Get-InstallFileHash $tool) -cne $layoutRecord.files."install_layout.py") {
                    throw "Служебный модуль удаления не совпадает с паспортом программы."
                }
            }
            Write-Host "Проверяю состав установки..."
            $reportText = & $runtime -B $tool --target $Target --data-dir $DataDir --uninstall-report
            if ($LASTEXITCODE -ne 0) { throw "Проверка состава установки не пройдена." }
            $report = $reportText | ConvertFrom-Json -ErrorAction Stop
            $names = @($report.files.PSObject.Properties.Name)
            # Полный список — файлом: в установке десятки тысяч файлов среды, на экране — сводка по папкам.
            $listPath = Join-Path ([IO.Path]::GetTempPath()) ("rus-transcriber-uninstall-{0:yyyyMMdd-HHmmss}.txt" -f (Get-Date))
            [IO.File]::WriteAllLines($listPath, [string[]]$names, (New-Object Text.UTF8Encoding $false))
            Write-Host "Папка программы: $Target"
            Write-Host "Папка данных сохраняется: $DataDir"
            Write-Host "Будут удалены файлы поставки и среды из паспорта установки ($($names.Count)):"
            $groups = @{}
            foreach ($n in $names) {
                $group = if ($n.Contains("/")) { $n.Substring(0, $n.IndexOf("/")) } else { "(корень)" }
                $groups[$group] = 1 + $groups[$group]
            }
            foreach ($group in @($groups.Keys | Sort-Object)) { Write-Host "    ${group}: $($groups[$group])" -ForegroundColor Yellow }
            Write-Host "  Полный список: $listPath"
            Write-Host "  Файлы app и корня сверяются с паспортом перед удалением: изменённые остаются."
            Write-Host "  Файлы .venv, runtime и cache удаляются по перечню. Чужие файлы и папка данных остаются."
            if (-not $Yes) {
                if ($nonInteractive) { throw "Для подтверждённого удаления без терминала укажите -Yes." }
                $answer = Read-Host "Удалить эти файлы? [y/N]"
                if ($answer -notmatch '^(y|yes|д|да)$') { Write-Host "Удаление отменено."; exit 0 }
            }
            if (-not $SkipClaudeConfig) {
                $claude = Select-ClaudeConfig
                if ($claude -and (Get-Process -Name "Claude" -ErrorAction SilentlyContinue)) {
                    throw "Закройте Claude Desktop перед отключением."
                }
                if ($claude) {
                    $null = & $runtime -B (Join-Path $uninstallSource "install_client.py") --config $claude --target $Target --data-dir $DataDir --remove
                    if ($LASTEXITCODE -ne 0) { throw "Не удалось отключить Claude. Файлы программы оставлены." }
                }
            }
            $removeRecord = @{
                schema = 1; action = "uninstall"; target_dir = $Target; data_dir = $DataDir
                manifest_sha256 = $report.manifest_sha256; files = $report.files
            }
            Write-InstallOperation $operationPath $removeRecord
        }
        Remove-VerifiedInstallation $removeRecord
        $remaining = @(Get-ChildItem -LiteralPath $Target -Force -Name | Where-Object { $_ -ne ".install.lock" })
        if ($remaining.Count) {
            Write-Host "Сохранённые остатки в папке программы:"
            Show-FileList $remaining -All
        }
        exit 0
    } catch { Fail $_.Exception.Message }
    finally { if ($lock) { $lock.Dispose() } }
}

# ================================ УСТАНОВКА ================================
Write-Host "Установка $Name в: $Target" -ForegroundColor Green
# ---------- перед изменениями: что ставится и не занята ли программа ----------
$isUpdate = (Test-Path -LiteralPath $passportPath -PathType Leaf)
if ($layoutRecord -and $layoutRecord.action -eq "uninstall") {
    Fail "Сначала завершите начатое удаление этой установки."
}
if ($layoutRecord -and $layoutRecord.action -eq "prepare-app" -and
    ($layoutRecord.source_dir -ine $Source -or $layoutRecord.copy_only -ne [bool]$AcceptanceCopyOnly)) {
    Fail "Прерванная установка начата из $($layoutRecord.source_dir); продолжите её оттуда же и в том же режиме."
}
if (-not $layoutRecord) {
    if ((Test-Path -LiteralPath $Target) -and (
        -not (Test-Path -LiteralPath $Target -PathType Container) -or
        @(Get-ChildItem -LiteralPath $Target -Force -ErrorAction Stop | Where-Object { $_.Name -cne ".install.lock" }).Count)) {
        Fail "Целевая папка занята, а подтверждённой установки в ней нет: $Target. Укажите пустую папку через -Target."
    }
    if (-not $AcceptanceCopyOnly -and (Test-Path -LiteralPath $DataDir) -and (
        -not (Test-Path -LiteralPath $DataDir -PathType Container) -or @(Get-ChildItem -LiteralPath $DataDir -Force -ErrorAction Stop).Count)) {
        Fail "Папка данных занята: $DataDir. Укажите пустую папку через -DataDir."
    }
}
$runtimeDir = Join-Path $Target "runtime"
$runtimePy = Join-Path $runtimeDir "python.exe"
$venvDir = Join-Path $Target ".venv"
$runtimeDownloads = Join-Path $Target "cache\runtime-dl"
$runtimeBuilt = $false
$runtimeChange = $false
$runtimeReserved = $false
$reservedRuntime = $null
$buildPublished = $false
if (-not $AcceptanceCopyOnly) {
    try {
        Import-Module (Join-Path $Source "install-runtime.psm1") -ErrorAction Stop
        $RuntimeSpec = Read-RuntimeSpec (Join-Path $Source "runtime-versions.json")
        Assert-NoInstallLinks $DataDir
    } catch { Fail $_.Exception.Message }
    $srcVer = Get-ServerVersion $Source
    if ($Source -eq $Target) { $from = "запуск из папки программы" }
    elseif ($isUpdate) { $from = "сейчас установлена " + $(if ($oldVer = Get-ServerVersion $AppDir) { $oldVer } else { "версия неизвестна" }) }
    else { $from = "новая установка" }
    Write-Host "  версия программы: $srcVer ($from)"
    $src = Get-SourceState $Source
    if (-not $src.git) {
        Write-Host "  источник: папка без Git (архив или копия): $Source"
    } elseif (-not $src.gitTool) {
        Write-Host "  источник — клон Git, но команда git не найдена: проверить коммит и изменения нельзя" -ForegroundColor Yellow
    } else {
        $where = @()
        if ($src.tag) { $where += "тег $($src.tag)" }
        if ($src.onMain) { $where += "есть в origin/main (по последнему git fetch)" } else { $where += "нет в origin/main" }
        Write-Host "  источник: клон Git $Source, ветка $($src.branch), коммит $($src.commit) — $($where -join ', ')"
        if ($src.dirty.Count) {
            Write-Host "  в клоне есть незакоммиченные изменения ($($src.dirty.Count)):" -ForegroundColor Yellow
            $src.dirty | Select-Object -First 10 | ForEach-Object { Write-Host "    $_" -ForegroundColor Yellow }
        }
    }
    if (-not $src.reviewed) {
        Write-Host "  Этот код не проверен: в main его нет, тега нет или есть незакоммиченные изменения." -ForegroundColor Yellow
        if ($AllowUnreviewedSource) {
            Write-Host "  продолжаю: указан -AllowUnreviewedSource" -ForegroundColor Yellow
        } elseif ($nonInteractive) {
            Fail ("Установка не начата, ничего не изменено. Ставьте из main или тега без незакоммиченных изменений; " +
                  "если этот код ставится сознательно — добавьте -AllowUnreviewedSource.")
        } else {
            $ans = Read-Host "  Всё равно установить? (y/N)"
            if (-not ($ans -match '^(y|д)')) { Write-Host "Установка отменена, ничего не изменено."; exit 0 }
        }
    }
    # Работающая программа держит файлы и библиотеки: обновление пакетов прошло бы наполовину.
    while ($isUpdate) {
        $split = Split-ProgramProcesses (Get-ProgramProcesses $Target)
        if (-not $split.jobs.Count -and -not $split.other.Count) { break }
        if ($split.jobs.Count) {
            Write-Host "Идёт обработка записи или тест скорости:" -ForegroundColor Yellow
            $split.jobs | ForEach-Object { Write-Host ("  {0} (PID {1})" -f $_.Name, $_.ProcessId) }
            Write-Host "Дождитесь окончания или отмените задачу (cancel_job), затем запустите установку снова."
            if ($nonInteractive) { Fail "Обновление не начато: идёт обработка. Ничего не изменено." }
        } else {
            if ($AllowRunningServer) { Fail "Обновление поставки требует закрыть сервер. -AllowRunningServer применить нельзя." }
            Write-Host "Программа сейчас работает (её запустило приложение ИИ-агента):" -ForegroundColor Yellow
            $split.other | ForEach-Object { Write-Host ("  {0} (PID {1})" -f $_.Name, $_.ProcessId) }
            Write-Host "Полностью закройте приложение ИИ-агента (например, Claude Desktop: значок в трее → Quit)."
            if ($nonInteractive) {
                Fail ("Обновление не начато: программа работает. Ничего не изменено. Закройте приложение ИИ-агента " +
                      "и повторите обновление. -AllowRunningServer не заменяет проверку работающих процессов.")
            }
        }
        $ans = Read-Host "Нажмите Enter, когда закроете, или введите q, чтобы выйти без изменений"
        if ($ans -match '^(q|й)') { Write-Host "Обновление отменено, ничего не изменено."; exit 0 }
    }
    # Повтор прерванной операции меняет среду только после проверки процессов: работающая программа держит её файлы.
    # runtime.new строится только под записью операции, а на чистой установке и вся .venv: их остатки — свои,
    # убираются и строятся заново. Пара среды, отложенная при смене версий, возвращается до новой проверки.
    try {
        if ($layoutRecord.action -cin @("prepare-app", "switch-app")) {
            $resumeLock = Open-InstallLock $Target
            try {
                if ($layoutRecord.reserved_runtime -and -not $layoutRecord.environment_ready -and
                    (Test-Path -LiteralPath $passportPath -PathType Leaf) -and
                    (Get-InstallFileHash $passportPath) -ceq $layoutRecord.previous_manifest_sha256) {
                    Restore-PreviousRuntimePair $Target $layoutRecord.reserved_runtime
                    $layoutRecord.PSObject.Properties.Remove("environment_inventory_sha256")
                    Write-InstallOperation $operationPath $layoutRecord -Replace
                }
                Remove-InterruptedEnvironment $Target ($null -eq $layoutRecord.previous_manifest_sha256) $RuntimeSpec
            } finally { $resumeLock.Dispose() }
        }
        try { $venvState = Get-InstallEnvironment $Target $RuntimeSpec }
        catch {
            if (-not $isUpdate) { throw }
            $originalSpec = Join-Path $Target "runtime-versions.json"
            Assert-NoInstallLinks $originalSpec
            if ((Get-InstallFileHash $originalSpec) -eq (Get-InstallFileHash (Join-Path $Source "runtime-versions.json"))) { throw }
            $oldPassport = Get-Content -LiteralPath $passportPath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
            if ((Get-InstallFileHash $originalSpec) -cne $oldPassport.files."runtime-versions.json") { throw }
            $oldSpec = Read-RuntimeSpec $originalSpec
            $venvState = Get-InstallEnvironment $Target $oldSpec
            if ($venvState -ne "ok") { throw "Нельзя подтвердить установленную пару среды." }
            $runtimeChange = $true
            $reservedRuntime = if ($layoutRecord.reserved_runtime) { $layoutRecord.reserved_runtime } else {
                "environment.previous-" + [Guid]::NewGuid().ToString("N")
            }
        }
    } catch { Fail $_.Exception.Message }
}

$insideProfile =$Target.StartsWith($env:USERPROFILE + "\", [StringComparison]::OrdinalIgnoreCase)
if ($AcceptanceCopyOnly) {
    Write-Host "  режим приёмки: проверки места, Python и ffmpeg пропущены"
} else {
Step "1/11" "Проверка места установки"
if (HasNonAscii $Target) {
    Fail ("В пути есть кириллица или другие не-латинские символы: $Target`n" +
          "Часть библиотек (OpenVINO, PyTorch) с такими путями работает ненадёжно.`n" +
          "Запустите с латинским путём, например:  .\install.ps1 -Target C:\rus-transcriber")
}
foreach ($od in @($env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial)) {
    if ($od -and ($Target -ieq $od.TrimEnd("\") -or $Target.StartsWith($od.TrimEnd("\") + "\", [StringComparison]::OrdinalIgnoreCase))) {
        Fail "Папка внутри OneDrive ($od). Синхронизация сломает окружение Python. Выберите другое место."
    }
}
$drive = (Split-Path -Qualifier $Target) + "\"
$free = (Get-PSDrive ($drive.Substring(0,1))).Free / 1GB
Write-Host ("  свободно на {0} {1:N1} ГБ (нужно около 8)" -f $drive, $free)
if ($free -lt 8) { Fail "Мало места. Освободите диск или укажите -Target на другом диске." }

if ($isUpdate -and -not (Test-Path -LiteralPath $operationPath)) {
    if ($venvState -ne "ok") { Fail "Окружение существующей установки не прошло проверку." }
    $preview = & $runtimePy -B (Join-Path $Source "install_layout.py") --source $Source --target $Target --data-dir $DataDir --check-update
    if ($LASTEXITCODE -ne 0) { Fail "Обновление не начато: проверка установленной копии не пройдена." }
    $updatePlan = $preview | ConvertFrom-Json -ErrorAction Stop
    if (@($updatePlan.stale).Count -and -not $KeepStaleFiles) {
        Write-Host "Устаревшие файлы подтверждённой поставки:"
        Show-FileList @($updatePlan.stale)
    }
    if ($ExtraFiles -eq "Show" -and @($updatePlan.preserved).Count) {
        Write-Host "Пользовательские файлы, которые будут сохранены:"
        Show-FileList @($updatePlan.preserved)
    }
}
Step "2/11" "Проверка ffmpeg (Python ставится в шаге 3 в папку программы, системный не нужен)"
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Host "  ffmpeg не найден, ставлю через winget..." -ForegroundColor Yellow
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Fail ("winget недоступен, поставьте ffmpeg вручную (https://www.gyan.dev/ffmpeg/builds/)`n" +
              "и добавьте папку с ffmpeg.exe в PATH, затем запустите снова:`n" + (Invoke-RerunHint))
    }
    winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) {
        Fail ("winget не смог установить ffmpeg (код $LASTEXITCODE).`n" +
              "Проверьте вручную: winget install --id Gyan.FFmpeg -e`n" +
              "Затем запустите снова:`n" + (Invoke-RerunHint))
    }
    # winget дописывает PATH в реестр; подхватываем его в текущем окне, чтобы не требовать перезапуска
    Update-SessionPath
    if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
        Fail ("ffmpeg установлен, но не виден в этом окне PowerShell.`n" +
              "Перезапустите PowerShell и запустите снова:`n" + (Invoke-RerunHint))
    }
    Write-Host "  ffmpeg готов" -ForegroundColor Green
} else { Write-Host "  ffmpeg найден" }
}

if ($AcceptanceCopyOnly -and $isUpdate -and -not (Test-Path -LiteralPath $operationPath)) {
    $testPython = (Get-Command python -ErrorAction Stop).Source
    $null = & $testPython -B (Join-Path $Source "install_layout.py") --source $Source --target $Target --data-dir $DataDir --check-update --copy-only
    if ($LASTEXITCODE -ne 0) { Fail "Копия для приёмки не прошла проверку перед обновлением." }
}

Step "3/11" "Папка программы, права доступа и частный Python $($RuntimeSpec.PythonVersion) с SQLite $($RuntimeSpec.SqliteVersion)"
New-Item -ItemType Directory -Path $Target -Force | Out-Null
$installLock = $null
try {
    try { $installLock = Open-InstallLock $Target } catch { Fail $_.Exception.Message }
if (-not (Test-Path -LiteralPath $operationPath)) {
    foreach ($leftover in @("app.new", "app.old", "runtime.new")) {
        if (Test-Path -LiteralPath (Join-Path $Target $leftover)) {
            Fail "В папке программы есть $leftover, но нет записи начатой установки. Её происхождение неизвестно: установка остановлена, файлы не тронуты."
        }
    }
    $oldManifestSha = $null
    if ($isUpdate) { $oldManifestSha = Get-InstallFileHash $passportPath }
    $preparing = @{
        schema = 1; action = "prepare-app"; target_dir = $Target; data_dir = $DataDir
        source_dir = $Source; copy_only = [bool]$AcceptanceCopyOnly; previous_manifest_sha256 = $oldManifestSha
        reserved_runtime = $reservedRuntime; source_commit = $src.commit
    }
    try { Write-InstallOperation $operationPath $preparing }
    catch { Fail "Не удалось записать начало операции установки." }

}
if (-not $insideProfile) {
    # вне профиля Windows по умолчанию дала бы право изменения всем пользователям — закрываем
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    icacls $Target /inheritance:r /grant:r "*${me}:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" /Q | Out-Null
    Check "права на папку"
    Write-Host "  доступ: только вы, SYSTEM и администраторы"
} else {
    Write-Host "  папка в вашем профиле: доступ только у вас (права профиля)"
}

if ($AcceptanceCopyOnly) {
    Write-Host "  режим приёмки: частный Python пропущен"
} else {
    if ($runtimeChange) {
        $state = Get-Content -LiteralPath $operationPath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ($state.reserved_runtime -cne $reservedRuntime -or
            (Get-InstallFileHash $passportPath) -cne $state.previous_manifest_sha256) {
            Fail "Не удалось подтвердить состояние смены среды."
        }
        Save-PreviousRuntimePair $Target $reservedRuntime
        $runtimeReserved = $true
        $previousPassportSha = $state.previous_manifest_sha256
        $venvState = "missing"
    }
    Write-Host "  runtime: $runtimeDir (NuGet python $($RuntimeSpec.PythonVersion), sqlite3.dll $($RuntimeSpec.SqliteVersion) с sqlite.org)"
    try { $runtimeBuilt = Initialize-PrivateRuntime $runtimeDir $runtimeDownloads $RuntimeSpec }
    catch { Fail "Не удалось подготовить частный Python: $($_.Exception.Message)" }
    if ($runtimeBuilt) {
        Write-Host "  готово: Python $($RuntimeSpec.PythonVersion), SQLite $($RuntimeSpec.SqliteVersion)" -ForegroundColor Green
    } else {
        Write-Host "  уже стоит и проверен (версии и хэш sqlite3.dll совпадают)" -ForegroundColor Green
    }
}
Step "4/11" "Подготовка проверенной копии app.new"
$manifestPython = if ($AcceptanceCopyOnly) { (Get-Command python -ErrorAction Stop).Source } else { $runtimePy }
$buildTool = Join-Path $Source "buildinfo.py"
# app.new, оставшаяся от прерванной подготовки той же операции (запись prepare-app), докопируется по перечню поставки;
# посторонний файл в ней останавливает установку без перезаписи
if (-not $layoutRecord -or $layoutRecord.action -ne "switch-app") {
    $stageArgs = @("--source", $Source, "--target", $Target, "--stage-app")
    if ($layoutRecord.action -eq "prepare-app") { $stageArgs += "--resume" }
    $null = & $manifestPython -B $buildTool @stageArgs
    if ($LASTEXITCODE -eq 3) { Fail-ChangedDelivery }
    if ($LASTEXITCODE -ne 0) { Fail "Не удалось подготовить копию app.new. Действующая копия не заменена." }
}
$publishTool = Join-Path $Source "install_layout.py"
$publishArgs = @("--source", $Source, "--target", $Target, "--data-dir", $DataDir)
if ($KeepStaleFiles) { $publishArgs += "--keep-stale" }
if ($AcceptanceCopyOnly) {
    $buildSummary = & $manifestPython -B $publishTool @publishArgs --copy-only
    if ($LASTEXITCODE -eq 3) { Fail-ChangedDelivery }
    if ($LASTEXITCODE -ne 0) { Fail "Не удалось опубликовать копию для приёмки." }
    Write-Host "  сборка: $buildSummary"
    exit 0
}

# кэш скачанных пакетов pip — общий для установок этого пользователя (обычное место pip): повторная установка
# не скачивает их снова; кэши моделей — внутри папки программы
$env:PIP_CACHE_DIR = Join-Path $env:LOCALAPPDATA "pip\Cache"
$env:HF_HOME       = Join-Path $Target "cache\huggingface"
$env:TORCH_HOME    = Join-Path $Target "cache\torch"

Step "5/11" "Виртуальное окружение"
$py = Join-Path $Target ".venv\Scripts\python.exe"
if (-not $isUpdate -or $venvState -ne "ok") {
# версии установленных пакетов (по имени дистрибутива; пустая строка — не установлен)
function Get-PkgVersions([string[]]$names) {
    $code = "import importlib.metadata as m,sys;d={(x.metadata['Name'] or '').lower().replace('_','-'):x.version for x in m.distributions()};[print(n+'='+d.get(n,'')) for n in sys.argv[1:]]"
    $map = @{}
    foreach ($line in @(& $py -c $code @names 2>$null)) {
        $kv = ([string]$line).Split("=", 2)
        if ($kv.Count -eq 2) { $map[$kv[0]] = $kv[1].Trim() }
    }
    return $map
}
# Закреплённые пакеты ставит только requirements-lock-windows.txt (версии и SHA-256), а gigaam — проверенный
# wheel из wheelhouse по models-lock.json. Свободных pip install без lock при создании среды больше нет.
$lockPath = Join-Path $Source "requirements-lock-windows.txt"
$modelsLockPath = Join-Path $Source "models-lock.json"
try {
    $lock = Read-PackageLock $lockPath
    $modelsLock = Get-Content -LiteralPath $modelsLockPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $gigaamPkg = $modelsLock.gigaam_package
    if ($modelsLock.schema -ne 1 -or -not $gigaamPkg -or ([string]$gigaamPkg.wheel_file) -notmatch '^gigaam-.+\.whl$' -or
        ([string]$gigaamPkg.wheel_sha256) -notmatch '^[0-9a-f]{64}$' -or ([string]$gigaamPkg.commit) -notmatch '^[0-9a-f]{40}$') {
        throw "models-lock.json не по формату (нужен gigaam_package с commit, wheel_file и wheel_sha256)"
    }
} catch { Fail "Закреплённый набор пакетов не читается: $($_.Exception.Message)" }
foreach ($bootName in @("pip", "wheel", "setuptools", "torch", "torchaudio", "faster-whisper")) {
    if (-not $lock.Lines.ContainsKey($bootName)) { Fail "В lock нет пакета ${bootName}: установка по lock невозможна." }
}
# Одна фаза установки: строки lock во временный файл (pip --hash принимает только файл требований) и
# pip install --require-hashes --no-deps: зависимости все уже перечислены в lock, разрешать заново нечего.
$lockTempDir = Join-Path ([IO.Path]::GetTempPath()) ("rt-lock-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $lockTempDir -Force | Out-Null
function Install-LockPhase([string]$what, [string[]]$lines, [string[]]$extra) {
    if (-not $lines.Count) { Fail "Фаза lock «$what» без строк: lock неполон." }
    $reqFile = Join-Path $lockTempDir (($what -replace '[^\w-]', '-') + ".txt")
    WriteUtf8NoBom $reqFile (($lines -join "`n") + "`n")
    & $py -m pip install --disable-pip-version-check --no-deps --require-hashes @extra -r $reqFile
    $rc = $LASTEXITCODE
    Remove-Item -LiteralPath $reqFile -Force -ErrorAction SilentlyContinue
    if ($rc -ne 0) { Fail "Ошибка установки пакета: $what (код $rc)" }
}
$donor = $null
if ($venvState -eq "missing") {
    $donor = Find-EnvironmentDonor $donorCandidates $Target $RuntimeSpec
    if ($EnvironmentFrom -and -not $donor) {
        Fail "В $($donorCandidates[0]) нет готовой среды на Python $($RuntimeSpec.PythonVersion) с SQLite $($RuntimeSpec.SqliteVersion) или там идёт установка. Ничего не изменено в ней; уберите -EnvironmentFrom, чтобы скачать пакеты."
    }
}
$donorVerified = $false
if ($donor) {
    # Состав донора сверяется с lock до копирования: версии всех пакетов lock, лишнего нет, а файлы gigaam
    # совпадают с манифестом. Заданный -EnvironmentFrom при несовпадении останавливает установку: молча
    # заменить его скачиванием нельзя. Найденный без флага донор при несовпадении просто не используется.
    $donorPy = Join-Path $donor ".venv\Scripts\python.exe"
    $actual = @{}
    $code = "import importlib.metadata as m;d={(x.metadata['Name'] or '').lower().replace('_','-'):x.version for x in m.distributions()};[print(n+'='+v) for n,v in sorted(d.items())]"
    foreach ($line in @(& $donorPy -I -B -c $code 2>$null)) {
        $kv = ([string]$line).Split("=", 2)
        if ($kv.Count -eq 2) { $actual[$kv[0]] = $kv[1].Trim() }
    }
    $donorWhy = Test-LockComposition $lock.Versions $actual @("gigaam")
    if (-not $donorWhy -and $actual["gigaam"] -cne [string]$gigaamPkg.version) {
        $donorWhy = "gigaam (в манифесте $($gigaamPkg.version), у донора '$($actual['gigaam'])')"
    }
    if (-not $donorWhy) {
        # Код пакета gigaam у донора — по хэшам файлов из манифеста; сам wheel для сверки не нужен.
        $expected = @{}
        foreach ($f in @($gigaamPkg.files)) { $expected[[IO.Path]::GetFileName([string]$f.path)] = [string]$f.sha256 }
        $gcode = "import sysconfig,hashlib,pathlib;p=pathlib.Path(sysconfig.get_paths()['purelib'])/'gigaam';[print(f.name+'='+hashlib.sha256(f.read_bytes()).hexdigest()) for f in sorted(p.glob('*.py'))]"
        $gotFiles = @{}
        foreach ($line in @(& $donorPy -I -B -c $gcode 2>$null)) {
            $kv = ([string]$line).Split("=", 2)
            if ($kv.Count -eq 2) { $gotFiles[$kv[0]] = $kv[1].Trim() }
        }
        foreach ($name in $expected.Keys) {
            if ($gotFiles[$name] -cne $expected[$name]) { $donorWhy = "файл gigaam/$name не совпал с манифестом"; break }
        }
        if (-not $donorWhy -and $gotFiles.Count -ne $expected.Count) { $donorWhy = "у донора не тот набор файлов gigaam" }
    }
    if ($donorWhy) {
        if ($EnvironmentFrom) {
            Fail "Среда $donor не совпадает с закреплённым lock (requirements-lock-windows.txt): $donorWhy. Установщик её не копирует и не подменяет молча: уберите -EnvironmentFrom для чистой установки по lock или обновите среду донора."
        }
        Write-Host "  готовая установка $donor не совпадает с lock ($donorWhy) — пакеты ставятся по lock заново" -ForegroundColor Yellow
        $donor = $null
    } else {
        $donorVerified = $true
        Write-Host "  состав готовой установки $donor совпадает с lock — пакеты берутся у неё" -ForegroundColor Green
    }
}
if ($donor) {
    try {
        Initialize-PrivateVenv $venvDir $runtimePy $venvState -WithoutPip
        $copied = Copy-EnvironmentPackages $donor $venvDir
        Write-Host "  пакеты взяты у готовой установки $donor ($copied файлов): заново не скачиваются" -ForegroundColor Green
    } catch {
        $why = $_.Exception.Message
        # .venv создана этим запуском (её не было): недокопированную убираем, Delete не заходит в ссылки
        try { if (Test-Path -LiteralPath $venvDir) { [IO.Directory]::Delete($venvDir, $true) } }
        catch { Fail "Пакеты готовой установки скопировать не удалось ($why), и недокопированную $venvDir убрать не удалось: $($_.Exception.Message)" }
        if ($EnvironmentFrom) { Fail "Пакеты из $donor скопировать не удалось: $why" }
        Write-Host "  пакеты готовой установки $donor скопировать не удалось ($why) — ставлю обычным путём" -ForegroundColor Yellow
        $donor = $null
    }
}
if (-not $donor) {
    try { Initialize-PrivateVenv $venvDir $runtimePy $venvState }
    catch { Fail $_.Exception.Message }
}
# Инструменты из lock первыми: setuptools нужен сборке единственного sdist-пакета lock.
Install-LockPhase "инструменты из lock (pip/wheel/setuptools)" @($lock.Lines["pip"], $lock.Lines["wheel"], $lock.Lines["setuptools"]) @("--only-binary", ":all:")

Step "6/11" "Пакеты по lock: PyTorch и остальные"
Install-LockPhase "PyTorch (процессор)" @($lock.Lines["torch"], $lock.Lines["torchaudio"]) @("--only-binary", ":all:", "--index-url", "https://download.pytorch.org/whl/cpu")
# pytorch-metric-learning держится в lock на 2.9.0: 3.x требует numpy>=2.5.3, а OpenVINO 2025.4.1 — numpy<2.4.0
$separate = @("pip", "wheel", "setuptools", "torch", "torchaudio", "faster-whisper")
Install-LockPhase "пакеты по lock" @($lock.WheelLines | Where-Object { $separate -cnotcontains ($_.Split("=")[0].ToLower().Replace("_", "-")) }) @("--only-binary", ":all:")
if ($lock.SdistLines.Count) {
    Install-LockPhase "sdist-пакеты lock (--no-build-isolation)" @($lock.SdistLines) @("--no-build-isolation")
}

Step "7/11" "OpenVINO-профиль, исключения метаданных и GigaAM"
# faster-whisper (CTranslate2) — альтернативный движок Whisper, выбирается тестом скорости (bench).
# Ставим с --no-deps: он тянет обычный onnxruntime, взаимно исключаемый с onnxruntime-openvino;
# onnxruntime нужен faster-whisper только для встроенного VAD, который не используется (docs/guide-tests.md).
Install-LockPhase "faster-whisper (--no-deps)" @($lock.Lines["faster-whisper"]) @("--only-binary", ":all:")
# Набор onnxruntime по lock — только onnxruntime-openvino: обычных, DirectML и GPU сборок быть не должно.
$onnx = Get-OnnxPlan (Get-PkgVersions @("onnxruntime", "onnxruntime-directml", "onnxruntime-gpu", "onnxruntime-openvino")) "1.24.1"
if ($onnx.remove.Count -or $onnx.reinstall) { Fail "После установки по lock набор onnxruntime не тот (удалять лишние сборки или ставить onnxruntime-openvino заново установщик не будет): установка остановлена до публикации." }
Write-Host "  onnxruntime-openvino 1.24.1 из lock, других сборок onnxruntime нет"
# под Windows модуль OpenVINO в onnxruntime берёт библиотеки из пакета openvino — версии должны совпадать
# (onnxruntime-openvino 1.24.x собран с OpenVINO 2025.4.1; с 2026.x — «ошибка 127» при загрузке)
# проверяем именно версию: одной проверки «import openvino» мало, потому что любая версия импортируется
$ov = & $py -c "import openvino; print(openvino.__version__.split('-')[0])" 2>$null
if ($ov -ne "2025.4.1") { Fail "OpenVINO $ov не совпадает с закреплённой в lock версией 2025.4.1. Установка остановлена до публикации." }
Write-Host "  OpenVINO 2025.4.1 — версия подходит"
# GigaAM: именно проверенный wheel по хэшу из models-lock.json. У сверенного донора код уже совпал с манифестом.
if ($donorVerified) {
    Write-Host "  GigaAM из сверенного донора (код совпал с манифестом) — не переустанавливаю"
} else {
    $wheelhouseDir = $Wheelhouse
    if (-not $wheelhouseDir) { $wheelhouseDir = $env:RUS_TRANSCRIBER_WHEELHOUSE }
    if (-not $wheelhouseDir) { $wheelhouseDir = [string]$gigaamPkg.wheelhouse_path }
    $wheelhouseDir = [Environment]::ExpandEnvironmentVariables([string]$wheelhouseDir)
    $wheelFile = Join-Path $wheelhouseDir ([string]$gigaamPkg.wheel_file)
    if (-not (Test-Path -LiteralPath $wheelFile -PathType Leaf)) {
        Fail "Проверенный wheel GigaAM не найден: $wheelFile. Он хранится вне репозитория: скачайте архив $($gigaamPkg.archive_url) (SHA-256 $($gigaamPkg.archive_sha256)), соберите wheel закреплёнными build-зависимостями из models-lock.json и положите файл в папку wheelhouse или укажите её через -Wheelhouse / RUS_TRANSCRIBER_WHEELHOUSE. По ветке main из GitHub пакет не ставится."
    }
    if ((Get-InstallFileHash $wheelFile) -cne ([string]$gigaamPkg.wheel_sha256)) {
        Fail "Wheel GigaAM $wheelFile не совпал с закреплённым SHA-256 из models-lock.json — не устанавливаю."
    }
    & $py -m pip install --disable-pip-version-check --no-deps $wheelFile; Check-Pip "gigaam (проверенный wheel)"
    Write-Host "  GigaAM установлен проверенным wheel $($gigaamPkg.wheel_file) (хэш сверен)"
}
Remove-Item -LiteralPath $lockTempDir -Recurse -Force -ErrorAction SilentlyContinue
}
# Окружение должно работать именно на runtime программы: тот же Python и та же SQLite, что закреплены
$venvFacts = Get-RuntimeFacts $py $RuntimeSpec.SqliteDllPath
if (-not (Test-RuntimeOk $runtimeDir $RuntimeSpec $py)) {
    Fail "Частная среда не прошла проверку SQLite перед публикацией."
}
if (-not ($venvFacts -and $venvFacts.base -ieq $runtimeDir -and $venvFacts.python -eq $RuntimeSpec.PythonVersion -and $venvFacts.sqlite -eq $RuntimeSpec.SqliteVersion -and [bool]$venvFacts.dll_ok)) {
    Fail "Окружение .venv не работает на Python $($RuntimeSpec.PythonVersion) с SQLite $($RuntimeSpec.SqliteVersion) из runtime программы. Установка остановлена."
}
Write-Host ("  окружение: Python {0}, SQLite {1} (из {2})" -f $venvFacts.python, $venvFacts.sqlite, $runtimeDir) -ForegroundColor Green
& $py -I -B -c "import openvino, onnxruntime; print('  OpenVINO видит:', openvino.Core().available_devices); print('  ONNX Runtime:', onnxruntime.get_available_providers())"
if ($LASTEXITCODE -ne 0) { Write-Host "  не удалось вывести список устройств OpenVINO/ONNX Runtime" -ForegroundColor Yellow }
Write-Host "  нужны CPU и OpenVINOExecutionProvider; GPU желателен на Intel Arc; NPU не обязателен (на Meteor Lake он для GigaAM не используется)" -ForegroundColor DarkGray
# OpenVINO GPU/NPU — плагины Intel: на графике AMD/NVIDIA их не будет, и это не ошибка.
$nonIntel = Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -and $_.Name -notmatch 'Intel' }
if ($nonIntel) {
    $names = ($nonIntel | ForEach-Object { $_.Name }) -join ', '
    Write-Host "  Видео: $names." -ForegroundColor DarkGray
    Write-Host "  OpenVINO GPU/NPU работают только на Intel — отсутствие GPU в списке выше для этой видеокарты не ошибка и не требует драйверов:" -ForegroundColor DarkGray
    Write-Host "  тест скорости сам выберет процессор. Для Whisper обычно быстрее whisper-ct2 (faster-whisper): bench.py --only whisper-ct2,whisper-cpu." -ForegroundColor DarkGray
    Write-Host "  Задействовать видеокарту можно через DirectML (пакет onnxruntime-directml) — замена пакета по согласованию: bench.py --only dml-gpu,whisper-dml" -ForegroundColor DarkGray
}

Step "8/11" "Публикация программы и базы записей"
& $py -I -B -c "import mcp, openvino, onnxruntime, pymorphy3, gigaam"
if ($LASTEXITCODE -ne 0) { Fail "Не удалось загрузить компоненты программы. Новая копия не опубликована." }
$buildSummary = & $manifestPython -B $publishTool @publishArgs
if ($LASTEXITCODE -eq 3) { Fail-ChangedDelivery }
if ($LASTEXITCODE -ne 0) { Fail "Публикация прервана. Состояние операции сохранено в папке программы." }
$buildPublished = $true
Write-Host "  сборка: $buildSummary"
Set-Location $AppDir
Step "9/11" "Выбор настроек Claude Desktop"
$claudePath = if (-not $SkipClaudeConfig) { Select-ClaudeConfig }
Step "10/11" "Подключение к Claude Desktop"
if ($claudePath) {
    if ($nonInteractive -and (Get-Process -Name "Claude" -ErrorAction SilentlyContinue)) {
        Write-Host "Программа установлена. Подключение пропущено: закройте Claude Desktop и повторите настройку." -ForegroundColor Yellow
    } else {
        while (Get-Process -Name "Claude" -ErrorAction SilentlyContinue) {
            $null = Read-Host "Закройте Claude Desktop полностью и нажмите Enter"
            Start-Sleep -Seconds 2
        }
        $oldInstallToken = $env:RUS_TRANSCRIBER_INSTALL_TOKEN
        try {
            $env:RUS_TRANSCRIBER_INSTALL_TOKEN = if ($KeepSavedToken) { $null } else { ([string]$Token).Trim() }
            $clientTool = Join-Path $AppDir "install_client.py"
            $clientArgs = @("--config", $claudePath, "--target", $Target, "--data-dir", $DataDir)
            $result = & $manifestPython -B $clientTool @clientArgs
            if ($LASTEXITCODE -eq 3 -and -not $nonInteractive) {
                $replace = Read-Host "Запись rus-transcriber указывает на другую установку. Заменить её? [y/N]"
                if ($replace -match '^(y|yes|д|да)$') {
                    $result = & $manifestPython -B $clientTool @clientArgs --replace-other
                }
            }
            if ($LASTEXITCODE -ne 0) {
                Write-Host "Программа установлена. Подключение Claude нужно повторить: $claudePath." -ForegroundColor Yellow
                $script:InstallProblems += "не удалось обновить настройки Claude"
            } elseif ($result -eq "changed") {
                Write-Host "Подключение Claude записано: $claudePath"
            }
        } finally { $env:RUS_TRANSCRIBER_INSTALL_TOKEN = $oldInstallToken }
    }
} elseif ($SkipClaudeConfig) {
    Write-Host "Подключение Claude пропущено (-SkipClaudeConfig)."
}

Step "11/11" "Самопроверка (тесты в отдельной временной папке, проверка файлов, морфология)"
$selfCheckOk = $true
if ($SkipSelfCheck) {
    Write-Host "  пропущено (-SkipSelfCheck); запустить позже: & '$py' '$AppDir\selfcheck.py'"
} else {
    # selfcheck.py сам изолирует папку данных и TEMP для тестов; настоящие данные не трогаются
    # «12 мин» — TESTS_TIMEOUT в selfcheck.py (сверяет tests/test_selfcheck.py)
    Write-Host "  идут тесты: обычно несколько минут, предел — 12 мин. Окно не закрывайте, это не зависание"
    $prevEnc = [Console]::OutputEncoding
    $prevUtf8 = $env:PYTHONUTF8; $prevIo = $env:PYTHONIOENCODING
    try {
        [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
        $env:PYTHONUTF8 = "1"; $env:PYTHONIOENCODING = "utf-8"
        $raw = (& $py -B (Join-Path $AppDir "selfcheck.py") 2>$null) -join "`n"
    } finally {
        [Console]::OutputEncoding = $prevEnc; $env:PYTHONUTF8 = $prevUtf8; $env:PYTHONIOENCODING = $prevIo
    }
    $sc = $null
    try { $sc = $raw | ConvertFrom-Json } catch { }
    if (-not $sc) {
        $selfCheckOk = $false
        Write-Host "  самопроверка не дала результата; запустите вручную: & '$py' '$AppDir\selfcheck.py'" -ForegroundColor Yellow
    } else {
        $selfCheckOk = [bool]$sc.ok
        $t = $sc.tests
        if ($t -and $t.error) {
            # тесты не запустились или не уложились в предел: чисел нет, причина — текстом
            Write-Host "  самопроверка: $($t.error); запустите вручную: & '$py' '$AppDir\selfcheck.py'" -ForegroundColor Yellow
        } else {
            $line = "  {0}: тестов {1}, падений {2}, ошибок {3}, пропусков {4}" -f $sc.summary, $t.ran, $t.failures, $t.errors, $t.skipped
            # Ожидаемые падения (@unittest.expectedFailure) — известные ограничения, не падения; показываются отдельно
            if ([int]$t.expected_failures -gt 0) { $line += ", ожидаемых падений {0}" -f $t.expected_failures }
            if ([int]$t.unexpected_successes -gt 0) { $line += ", неожиданных успехов {0} (имена — запуск тестов с -v)" -f $t.unexpected_successes }
            if ($selfCheckOk) { Write-Host $line -ForegroundColor Green } else { Write-Host $line -ForegroundColor Yellow }
            foreach ($f in @($t.failed)) { if ($f) { Write-Host "    $($f.kind): $($f.test)" -ForegroundColor Yellow } }
            # параллельный запуск тестов (RT_SELFCHECK_JOBS=1 — по-старому, одним процессом): нарушения самого запуска и откат
            foreach ($rp in @($t.run_problems)) { if ($rp) { Write-Host "    запуск тестов: $rp" -ForegroundColor Yellow } }
            if ($t.fallback) { Write-Host "  параллельный запуск тестов не удался, тесты прошли одним процессом: $($t.fallback)" -ForegroundColor DarkGray }
        }
        if ($sc.check_repo -and $sc.check_repo.partial) { Write-Host "  проверка файлов частичная: $($sc.check_repo.note)" -ForegroundColor DarkGray }
        if ($sc.database -and -not $sc.database.ok) { Write-Host "  база записей: $($sc.database.error)" -ForegroundColor Yellow }
        # наблюдение: версии Python и SQLite на каждой машине в одном виде (то же — в runtime\runtime-info.json)
        $rt = $sc.runtime
        if ($rt) {
            $wal = if ($rt.wal_reset_fixed -eq $true) { "есть" } elseif ($rt.wal_reset_fixed -eq $false) { "НЕТ" } else { "не определено" }
            $rtLine = "  среда: Python {0}, SQLite {1}, исправление WAL-reset: {2}, runtime программы: {3}" -f $rt.python, $rt.sqlite, $wal, $(if ($rt.private_runtime) { "да" } else { "нет" })
            Write-Host $rtLine -ForegroundColor $(if (@($rt.warnings).Count) { "Yellow" } else { "Green" })
            foreach ($w in @($rt.warnings)) { if ($w) { Write-Host "    $w" -ForegroundColor Yellow } }
        }
    }
}
# Итог установки: версии, WAL-reset и идентификатор сборки программы.
try {
    if ($venvFacts) {
        $last = [ordered]@{
            at = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ss"); python = $venvFacts.python; sqlite = $venvFacts.sqlite
            wal_reset_fixed = $(if (-not $SkipSelfCheck -and $sc -and $sc.runtime) { $sc.runtime.wal_reset_fixed } else { $null })
            selfcheck_ok = $(if ($SkipSelfCheck) { $null } else { [bool]$selfCheckOk })
            build = [string]$buildSummary; runtime_built_now = [bool]$runtimeBuilt
        }
        Save-RuntimeInstallReport $runtimeDir $RuntimeSpec ([pscustomobject]$last)
    }
} catch { Write-Host "  не удалось дописать runtime-info.json: $($_.Exception.Message)" -ForegroundColor DarkGray }

Write-Host "`nГотово. Программа, модели и кэши: $Target" -ForegroundColor Green
Write-Host "Папка данных: $DataDir" -ForegroundColor Green
Write-Host "Дальше — тест скорости. Попросите ИИ-агента (например, Claude Desktop): «запусти тест скорости на C:\...\запись.mp3»,"
Write-Host "или вручную:  `$env:HF_TOKEN='hf_...'; & '$py' '$AppDir\bench.py' 'C:\путь\к\записи.mp3'"
if ($isUpdate) { Write-Host "После обновления перезапустите приложение ИИ-агента (например, Claude Desktop), чтобы сервер подхватил новые файлы." -ForegroundColor Yellow }
if (-not $selfCheckOk) {
    Write-Host "Установка завершена, но самопроверка нашла проблемы (см. шаг 11). Код выхода 2." -ForegroundColor Yellow
}
if ($script:InstallProblems.Count) {
    Write-Host "Установка завершена, но не всё удалось (код выхода 2):" -ForegroundColor Yellow
    $script:InstallProblems | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
}
if (-not $selfCheckOk) { exit 2 }
if ($script:InstallProblems.Count) { exit 2 }
} catch { Fail $_.Exception.Message }
finally {
    if ($runtimeReserved -and -not $buildPublished) {
        try {
            $pending = Get-Content -LiteralPath $operationPath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
            if (-not $pending.environment_ready -and (Get-InstallFileHash $passportPath) -ceq $previousPassportSha) {
                Restore-PreviousRuntimePair $Target $reservedRuntime
            }
        } catch { Write-Host "Не удалось вернуть предыдущую среду. Операция остаётся заблокированной: $($_.Exception.Message)" -ForegroundColor Red }
    }
    if ($installLock) { $installLock.Dispose() }
}
