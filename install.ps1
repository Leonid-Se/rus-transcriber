<#
Установка rus-transcriber для Intel Core Ultra / Windows 11.

  powershell -ExecutionPolicy Bypass -File .\install.ps1
      ставит в %LOCALAPPDATA%\rus-transcriber (личная папка, не синхронизируется с OneDrive)

  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Target D:\rus-transcriber
      ставит в другую папку и закрывает к ней доступ всем, кроме вас, SYSTEM и администраторов
      (нужно, если в имени пользователя Windows есть кириллица или мало места на C:)

  powershell -ExecutionPolicy Bypass -File .\install.ps1 -DataDir D:\rus-transcriber-data
      папка личных данных (голосовые профили, словари групп, настройки, задачи): по умолчанию
      %APPDATA%\rus-transcriber-data; путь записывается в настройки сервера (RUS_TRANSCRIBER_DATA)

  Python: программа работает только на Python 3.13 с SQLite 3.54.1. Установщик сам кладёт их в
  <папка программы>\runtime (NuGet-пакет python и sqlite3.dll с sqlite.org, хэши закреплены в $RuntimeSpec);
  системный Python не нужен и не меняется. Если .venv построена на другом Python, установщик отказывает
  до любых изменений: её переход выполняется отдельно.

  Обновление уже стоящей программы — тот же запуск из папки новой версии. Перед изменениями
  установщик показывает версии и коммит источника, проверяет, что программа не занята, и
  обновляет библиотеки в существующей .venv на частном Python; в конце запускает самопроверку.
      -KeepSavedToken        не спрашивать токен Hugging Face: оставить сохранённый в настройках
                             (без терминала вопрос не задаётся и так)
      -AllowRunningServer    обновлять, пока работает только сервер программы (его запустило
                             приложение ИИ-агента); идущая обработка записи всё равно останавливает
      -AllowUnreviewedSource ставить из клона с незакоммиченными изменениями или из коммита,
                             которого нет в origin/main и на котором нет тега
      -SkipSelfCheck         не запускать самопроверку в конце
      -KeepStaleFiles        не удалять устаревшие файлы прежней сборки (по умолчанию они удаляются
                             сами, список печатается до копирования): оставить и только показать.
                             Оставленные (и не удалённые из-за ошибки: файл только для чтения, сбой
                             копирования) остаются в build-info.json новой сборки, поэтому при
                             следующем обновлении их предложат удалить снова
      -ExtraFiles <режим>    что делать с файлами в tools/tests/examples, которых нет в комплекте и
                             которых прежняя сборка не ставила (возможно, ваши): Show — показать и
                             оставить (умолчание без терминала), Delete — удалить, Keep — оставить
                             без списка. В терминале без параметра установщик спрашивает; удалить —
                             только ответ y, yes, д или да, всё остальное, в том числе пустой
                             ответ, — «оставить». Файлы, которые ставила прежняя сборка (список в
                             build-info.json), не изменились и пропали из комплекта, удаляются
                             сами и перечисляются; изменённые вами и файлы корня вне списка не
                             удаляются никогда — только показываются. Без прежнего build-info.json
                             устаревшие файлы определить нельзя и автоматически ничего не удаляется
                             (удаляет только явный -ExtraFiles Delete или ответ «да»).
      Код выхода 2 — установка выполнена, но что-то не удалось: ошибка копирования файла, удаление
      устаревшего файла (например, только для чтения) или самопроверка. Исключение — если не
      перезаписался уже установленный файл (например, занятый другой программой): сборка не проходит
      проверку состава, код выхода 1, а не 2; после закрытия программы повтор даёт 0.

  powershell -ExecutionPolicy Bypass -File .\install.ps1 -AcceptanceCopyOnly -Target <sandbox>\program
      -DataDir <sandbox>\data -SkipClaudeConfig
      только копирование runtime-файлов для локальной приёмки; требует
      RUS_TRANSCRIBER_ACCEPTANCE_SANDBOX=1, а обе папки должны лежать внутри одной изолированной
      папки с файлом-меткой rus-transcriber-acceptance.sandbox (её создаёт тест приёмки во временной
      папке). Настоящие папки программы и данных, а также ссылки (junction/symlink) не принимаются.

  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
      сначала проверяет, что программа не работает, и показывает, что будет удалено;
      затем спрашивает: удалить программу и убрать её из настроек приложения ИИ-агента
      (по умолчанию да), удалить служебные данные (по умолчанию НЕТ), удалить резервные
      копии настроек с токеном (по умолчанию НЕТ). Аудиозаписи, стенограммы, конспекты и
      база state.sqlite3 не удаляются никогда.
      Без вопросов (для ИИ-агента): -Yes и -RemoveData или -KeepData, по желанию -RemoveConfigBackups

При обновлении установщик не меняет папку данных, базу записей и сохранённый токен. База новой установки подготавливается отдельно командой rt.py db-init.
#>
param(
    [string]$Target = "",
    [string]$DataDir = "",
    [string]$Token = "",
    [switch]$SkipClaudeConfig,
    [switch]$AcceptanceCopyOnly,
    [switch]$Uninstall,
    [switch]$Yes,
    [switch]$RemoveData,
    [switch]$KeepData,
    [switch]$RemoveConfigBackups,
    [switch]$KeepSavedToken,
    [switch]$AllowRunningServer,
    [switch]$AllowUnreviewedSource,
    [switch]$SkipSelfCheck,
    [string]$ExtraFiles = "",
    [switch]$KeepStaleFiles
)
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
        Write-Host "Если выше есть CERTIFICATE_VERIFY_FAILED / certificate has expired, см. инструкцию: $(Join-Path $Target 'docs\model-download-certificate.md')" -ForegroundColor Yellow
        Fail "Ошибка установки пакета: $what (код $LASTEXITCODE)"
    }
}
function Step($n, $msg) { Write-Host "`n[$n] $msg" -ForegroundColor Cyan }
function HasNonAscii($s) { return $s -match '[^\x00-\x7F]' }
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
if ($ExtraFiles -and @("Show", "Delete", "Keep") -notcontains $ExtraFiles) {
    Fail "-ExtraFiles принимает Show (показать), Delete (удалить) или Keep (оставить); получено: $ExtraFiles"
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
    $prefix = $root + [IO.Path]::DirectorySeparatorChar
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        ($chain -notcontains [int]$_.ProcessId) -and (
            ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) -or
            ($_.Name -match '^(python|pythonw|opencode)' -and $_.CommandLine -and
             $_.CommandLine.IndexOf($root, [StringComparison]::OrdinalIgnoreCase) -ge 0))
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
# Как поступить с токеном Hugging Face: given (передан -Token), saved (оставить сохранённый),
# none (пропустить), ask (спросить человека).
function Get-TokenMode([string]$token, [bool]$keepSaved, [string]$saved, [bool]$noTerminal) {
    if ($token) { return "given" }
    if ($keepSaved -or $noTerminal) { if ($saved) { return "saved" } else { return "none" } }
    return "ask"
}
# Что делать с файлами в tools/tests/examples, которых нет в комплекте и которых не ставила прежняя
# сборка: Show (показать и оставить), Delete, Keep (оставить без списка) или Ask (спросить в терминале).
# Умолчание без терминала — Show: ничего не удаляется, пока человек не скажет иначе.
function Get-ExtraFilesMode([string]$mode, [bool]$noTerminal) {
    if ($mode) { return @("Show", "Delete", "Keep") | Where-Object { $_ -ieq $mode } | Select-Object -First 1 }
    if ($noTerminal) { return "Show" }
    return "Ask"
}
# Ответ на вопрос «Удалить эти файлы?»: удалить только по явному «y», «yes», «д» или «да» (целым словом);
# пустой ответ и любое другое слово («дальше», «yellow», «n») — оставить.
function Get-ExtraFilesAnswer([string]$answer) {
    if ($answer -match '^\s*(y|yes|д|да)\s*$') { return "Delete" }
    return "Keep"
}
# Печатает имена файлов отступом, не больше 20 строк.
function Show-FileList([string[]]$names, [switch]$All) {
    $shown = @($names)
    if (-not $All) { $shown = @($names | Select-Object -First 20) }
    foreach ($n in $shown) { Write-Host "    $n" -ForegroundColor Yellow }
    if ($shown.Count -lt @($names).Count) { Write-Host "    и ещё $(@($names).Count - $shown.Count)" -ForegroundColor Yellow }
}
# Копирование с учётом ошибок: после любой неудачи удалять файлы нельзя (смесь версий не должна ещё и терять файлы).
$script:CopyFailed = $false
function Copy-Checked([string]$Path, [string]$Destination, [switch]$Literal, [switch]$Recurse) {
    try {
        if ($Literal) { Copy-Item -LiteralPath $Path -Destination $Destination -Force -ErrorAction Stop }
        elseif ($Recurse) { Copy-Item -Path $Path -Destination $Destination -Recurse -Force -ErrorAction Stop }
        else { Copy-Item -Path $Path -Destination $Destination -Force -ErrorAction Stop }
    } catch {
        $script:CopyFailed = $true
        $script:InstallProblems += "не удалось скопировать $Path"
        Write-Host "  не удалось скопировать $Path : $($_.Exception.Message)" -ForegroundColor Red
    }
}
# Что не удалось в ходе установки (ошибка копирования, удаление устаревшего): установка продолжается,
# но завершается кодом 2 и перечисляет эти пункты в конце.
$script:InstallProblems = @()
# Копирует папку по файлам: ошибка одного файла не останавливает остальные (иначе копирование на
# первой ошибке оставляло бы часть папки), но запоминается (Copy-Checked) и ведёт к коду выхода 2.
function Copy-Tree([string]$From, [string]$To) {
    New-Item -ItemType Directory -Path $To -Force | Out-Null
    $prefix = $From.TrimEnd("\") + "\"
    foreach ($d in @(Get-ChildItem -LiteralPath $From -Recurse -Directory -Force -ErrorAction SilentlyContinue)) {
        New-Item -ItemType Directory -Path (Join-Path $To $d.FullName.Substring($prefix.Length)) -Force | Out-Null
    }
    foreach ($f in @(Get-ChildItem -LiteralPath $From -Recurse -File -Force -ErrorAction SilentlyContinue)) {
        Copy-Checked $f.FullName (Join-Path $To $f.FullName.Substring($prefix.Length)) -Literal
    }
}
# Windows не меняет написание имени существующего файла при копировании поверх: если в новой версии файл
# называется иначе только регистром (Foo.py -> foo.py), в установленной копии остаётся старое имя, и сборка
# выглядит изменённой. Имя сравнивается по точному написанию (-cne), а не через Test-Path.
function Sync-NameCase([string]$FromDir, [string]$ToDir, [string[]]$Only = @()) {
    if (-not (Test-Path -LiteralPath $ToDir -PathType Container)) { return }
    $have = @(Get-ChildItem -LiteralPath $ToDir -Force -ErrorAction SilentlyContinue)
    foreach ($s in @(Get-ChildItem -LiteralPath $FromDir -Force -ErrorAction SilentlyContinue)) {
        if ($Only.Count -and $Only -cnotcontains $s.Name) { continue }
        $hit = $have | Where-Object { $_.Name -ieq $s.Name -and $_.Name -cne $s.Name } | Select-Object -First 1
        $name = $s.Name
        if ($hit -and -not ($hit.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            $tmp = $hit.Name + ".rename-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
            try {
                Rename-Item -LiteralPath $hit.FullName -NewName $tmp -ErrorAction Stop
                Rename-Item -LiteralPath (Join-Path $ToDir $tmp) -NewName $s.Name -ErrorAction Stop
                Write-Host "  имя приведено к написанию новой версии: $($hit.Name) -> $($s.Name)" -ForegroundColor DarkGray
            } catch {
                $script:InstallProblems += "не удалось сменить регистр имени $($hit.Name)"
                Write-Host "  не удалось сменить регистр имени $($hit.Name) -> $($s.Name): $($_.Exception.Message)" -ForegroundColor Red
                if (Test-Path -LiteralPath (Join-Path $ToDir $tmp)) { Rename-Item -LiteralPath (Join-Path $ToDir $tmp) -NewName $hit.Name -ErrorAction SilentlyContinue }
                $name = $hit.Name
            }
        }
        if ($s.PSIsContainer -and -not ($s.Attributes -band [IO.FileAttributes]::ReparsePoint)) { Sync-NameCase $s.FullName (Join-Path $ToDir $name) }
    }
}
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
function Invoke-RerunHint {
    return "  powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`""
}

# ---------- частный Python 3.13 и SQLite 3.54.1 (проверяется tests/install_runtime_harness.ps1) ----------
# Программа работает только на этом выпуске: NuGet-пакет python (Python Software Foundation) и sqlite3.dll с
# sqlite.org кладутся в <папка программы>\runtime; системный Python и его SQLite не используются. Смена выпуска —
# отдельный PR с новыми хэшами (таблица повторена в THIRD_PARTY_NOTICES.md, их сверяет tests/test_install_runtime.py).
# SHA3-256 архива SQLite в PowerShell 5.1 не посчитать — его считает скачанный Python (hashlib), см. Build-PrivateRuntime.
$RuntimeSpec = @{
    PythonVersion   = "3.13.17"
    PythonUrl       = "https://api.nuget.org/v3-flatcontainer/python/3.13.17/python.3.13.17.nupkg"
    PythonSha512    = "0e667928bb4f19573c6cd88f65133b2e07b243a5c716f335b56aa66bb9ec6f82328256d22c3a29e23a0276ac5c6a6d786211feab524890ad1e56629196c6b29c"
    SqliteVersion   = "3.54.1"
    SqliteUrl       = "https://sqlite.org/2026/sqlite-dll-win-x64-3540100.zip"
    SqliteZipSha256 = "f436f53ad8f965af43f3817b42c99c0689e6787f6b7ace208fe38dab7ffc4971"
    SqliteZipSha3   = "c2d09c8babb9399277055c057c97a53f1ffd7c5f11d0c1f2118ffdfa39f2daa4"
    SqliteDllSha256 = "4b59d3cded9dc1608544160f3b4b10ac974c6ac0d6ffc23064e5f4c8dbd05aea"
}
function Test-FileHash([string]$Path, [string]$Algorithm, [string]$Expected) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    return ((Get-FileHash -LiteralPath $Path -Algorithm $Algorithm).Hash -ieq $Expected)
}
# Скачивание во временный файл рядом и переименование: обрыв не оставляет похожего на целый файла; готовый файл
# с тем же именем не перезаписывается (Move-Item без -Force).
function Get-WebFile([string]$Url, [string]$Dest) {
    $part = "$Dest.part-" + [guid]::NewGuid().ToString("N")
    $wc = New-Object Net.WebClient
    try { $wc.DownloadFile($Url, $part); Move-Item -LiteralPath $part -Destination $Dest -ErrorAction Stop }
    catch { Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue; throw }
    finally { $wc.Dispose() }
}
# Файл с проверкой хэша: уже лежащий с верным хэшем не скачивается заново. Уже лежащий с другим хэшем не заменяется и
# не удаляется (откуда он, неизвестно): отказ. Удаляется только файл, который скачан сейчас и не прошёл проверку.
function Get-VerifiedFile([string]$Url, [string]$Dest, [string]$Algorithm, [string]$Expected) {
    Assert-NoInstallLinks $Dest
    New-Item -ItemType Directory -Path (Split-Path $Dest -Parent) -Force -ErrorAction Stop | Out-Null
    if (Test-Path -LiteralPath $Dest) {
        if (Test-FileHash $Dest $Algorithm $Expected) { return }
        throw "В папке загрузок уже есть файл $Dest, но его хэш $Algorithm не совпал с закреплённым. Установщик его не заменяет и не удаляет: переименуйте или удалите его сами и запустите установку снова."
    }
    Get-WebFile $Url $Dest
    if (-not (Test-FileHash $Dest $Algorithm $Expected)) {
        Remove-Item -LiteralPath $Dest -Force -ErrorAction SilentlyContinue
        throw "Скачанный файл не прошёл проверку $Algorithm (хэш не совпал с закреплённым): $Url"
    }
}
# Распаковка записей архива под префиксом $Prefix (например "tools/") в $Dest. Имена с «..», абсолютные, с диском
# или «:» и всё, что после разбора выходит из $Dest, — отказ. Возвращает число файлов.
function Expand-ZipEntries([string]$Zip, [string]$Dest, [string]$Prefix = "") {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $root = [IO.Path]::GetFullPath($Dest).TrimEnd("\") + "\"
    $archive = [IO.Compression.ZipFile]::OpenRead($Zip)
    try {
        $count = 0
        foreach ($e in $archive.Entries) {
            $name = $e.FullName
            if ($Prefix -and -not $name.StartsWith($Prefix, [StringComparison]::Ordinal)) { continue }
            $rel = $name.Substring($Prefix.Length)
            if (-not $rel -or $rel.EndsWith("/")) { continue }
            if ($rel -match '(^|[\\/])\.\.([\\/]|$)' -or $rel -match '^[\\/]' -or $rel.Contains(":")) {
                throw "Небезопасное имя записи в архиве: $name"
            }
            $target = [IO.Path]::GetFullPath((Join-Path $root ($rel -replace '/', '\')))
            if (-not $target.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
                throw "Запись архива выходит за папку назначения: $name"
            }
            New-Item -ItemType Directory -Path (Split-Path $target -Parent) -Force | Out-Null
            [IO.Compression.ZipFileExtensions]::ExtractToFile($e, $target, $true)
            $count++
        }
        return $count
    } finally { $archive.Dispose() }
}
# Что на самом деле видит Python из $PyExe: версия, разрядность, SQLite и лежит ли загруженная sqlite3.dll в DLLs\
# этого же Python (а не подхвачена чужая). Нет ответа — $null.
function Get-RuntimeFacts([string]$PyExe) {
    if (-not (Test-Path -LiteralPath $PyExe -PathType Leaf)) { return $null }
    $code = ("import sys,json,struct,os,sqlite3,ctypes; k=ctypes.windll.kernel32; k.GetModuleHandleW.restype=ctypes.c_void_p; " +
             "k.GetModuleFileNameW.argtypes=[ctypes.c_void_p,ctypes.c_wchar_p,ctypes.c_uint32]; h=k.GetModuleHandleW('sqlite3.dll'); " +
             "b=ctypes.create_unicode_buffer(1024); n=(k.GetModuleFileNameW(h,b,1024) if h else 0); " +
             "mine=os.path.normcase(os.path.realpath(os.path.join(sys.base_prefix,'DLLs','sqlite3.dll'))); " +
             "print(json.dumps({'python':'%d.%d.%d'%sys.version_info[:3],'bits':struct.calcsize('P')*8,'sqlite':sqlite3.sqlite_version," +
             "'base':os.path.realpath(sys.base_prefix),'dll_ok':bool(n) and os.path.normcase(os.path.realpath(b.value))==mine}))")
    try {
        $out = & $PyExe -I -B -S -c $code 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        return (([string]($out | Select-Object -Last 1)) | ConvertFrom-Json)
    } catch { return $null }
}
# $true — в $RuntimeDir стоит ровно закреплённый Python с закреплённой sqlite3.dll, и Python загружает именно её.
function Test-RuntimeOk([string]$RuntimeDir, $Spec, [string]$PyExe = (Join-Path $RuntimeDir "python.exe")) {
    $facts = Get-RuntimeFacts $PyExe
    if (-not $facts) { return $false }
    return ($facts.base -ieq $RuntimeDir -and $facts.python -eq $Spec.PythonVersion -and [int]$facts.bits -eq 64 -and $facts.sqlite -eq $Spec.SqliteVersion -and
            [bool]$facts.dll_ok -and (Test-FileHash (Join-Path $RuntimeDir "DLLs\sqlite3.dll") "SHA256" $Spec.SqliteDllSha256))
}
function Remove-DirNoFollow([string]$Path) {
    # [IO.Directory]::Delete не заходит в ссылки: ссылка удаляется сама, её цель остаётся
    if (Test-Path -LiteralPath $Path) { [IO.Directory]::Delete($Path, $true) }
}
# Собирает и проверяет runtime в новой папке $NewDir (её не должно быть); при любой ошибке убирает её и бросает исключение.
# Ничего вне $NewDir и $DownloadDir не меняет.
function Build-PrivateRuntime([string]$NewDir, [string]$DownloadDir, $Spec) {
    Assert-NoInstallLinks $NewDir
    Assert-NoInstallLinks $DownloadDir
    if (Test-Path -LiteralPath $NewDir) { throw "Папка $NewDir уже есть (остаток прежнего запуска): удалите её и повторите." }
    $nupkg = Join-Path $DownloadDir ("python." + $Spec.PythonVersion + ".nupkg")
    $sqlZip = Join-Path $DownloadDir ([IO.Path]::GetFileName(([Uri]$Spec.SqliteUrl).AbsolutePath))
    $sqlTmp = Join-Path $DownloadDir ("sqlite-" + $Spec.SqliteVersion + "-unpacked-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $NewDir -ErrorAction Stop | Out-Null
    try {
        Get-VerifiedFile $Spec.PythonUrl $nupkg "SHA512" $Spec.PythonSha512
        Get-VerifiedFile $Spec.SqliteUrl $sqlZip "SHA256" $Spec.SqliteZipSha256
        [void](Expand-ZipEntries $nupkg $NewDir "tools/")
        $py = Join-Path $NewDir "python.exe"
        $dll = Join-Path $NewDir "DLLs\sqlite3.dll"
        if (-not (Test-Path -LiteralPath $py) -or -not (Test-Path -LiteralPath $dll)) {
            throw "В пакете Python нет tools\python.exe или tools\DLLs\sqlite3.dll."
        }
        # SHA3-256 архива SQLite (хэш со страницы загрузок sqlite.org) считает только что проверенный Python
        $sha3Out = @(& $py -I -B -S -c "import hashlib,sys; print(hashlib.sha3_256(open(sys.argv[1],'rb').read()).hexdigest())" $sqlZip 2>$null)
        $sha3Code = $LASTEXITCODE   # Select-Object -First 1 в конвейере сбил бы код выхода
        $sha3 = [string]($sha3Out | Select-Object -Last 1)
        if ($sha3Code -ne 0 -or $sha3.Trim() -ine $Spec.SqliteZipSha3) {
            throw "Архив SQLite не прошёл проверку SHA3-256 (хэш не совпал со страницей загрузок sqlite.org)."
        }
        [void](Expand-ZipEntries $sqlZip $sqlTmp "")
        $newDll = Join-Path $sqlTmp "sqlite3.dll"
        if (-not (Test-FileHash $newDll "SHA256" $Spec.SqliteDllSha256)) { throw "sqlite3.dll из архива не совпала с закреплённым хэшем." }
        Move-Item -LiteralPath $dll -Destination ($dll + ".cpython-" + $Spec.PythonVersion + "-orig") -ErrorAction Stop
        Copy-Item -LiteralPath $newDll -Destination $dll -ErrorAction Stop
        Remove-DirNoFollow $sqlTmp
        if (-not (Test-RuntimeOk $NewDir $Spec)) {
            throw "Собранный runtime не прошёл проверку: ожидались Python $($Spec.PythonVersion) и SQLite $($Spec.SqliteVersion) из его папки DLLs."
        }
        $info = [ordered]@{
            python = $Spec.PythonVersion; sqlite = $Spec.SqliteVersion
            python_package_sha512 = $Spec.PythonSha512; sqlite_zip_sha256 = $Spec.SqliteZipSha256
            sqlite_dll_sha256 = $Spec.SqliteDllSha256; python_url = $Spec.PythonUrl; sqlite_url = $Spec.SqliteUrl
            built = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ss"); by = "install.ps1"
        }
        WriteUtf8NoBom (Join-Path $NewDir "runtime-info.json") (($info | ConvertTo-Json) + "`n")
    } catch {
        $why = $_.Exception.Message
        try { Remove-DirNoFollow $NewDir } catch { }
        try { Remove-DirNoFollow $sqlTmp } catch { }
        throw $why
    }
}
# Состояние .venv относительно runtime: missing — нет; ok — построена на этом runtime (home и version в pyvenv.cfg);
# foreign — построена на другом Python (системном, другой версии) или повреждена.
function Get-VenvState([string]$VenvDir, [string]$RuntimeDir, [string]$PythonVersion) {
    if (-not (Test-Path -LiteralPath $VenvDir)) { return "missing" }
    $cfg = Join-Path $VenvDir "pyvenv.cfg"
    if (-not (Test-Path -LiteralPath (Join-Path $VenvDir "Scripts\python.exe")) -or -not (Test-Path -LiteralPath $cfg)) { return "foreign" }
    $pyHome = ""; $ver = ""
    foreach ($l in @(Get-Content -LiteralPath $cfg -Encoding UTF8)) {
        if ($l -match '^\s*home\s*=\s*(.+?)\s*$') { $pyHome = $Matches[1] }
        elseif ($l -match '^\s*version\s*=\s*(.+?)\s*$') { $ver = $Matches[1] }
    }
    if (-not $pyHome) { return "foreign" }
    if ($pyHome -notmatch '^(?:[a-z]:\\|\\\\)') { return "foreign" }
    try { $a = [IO.Path]::GetFullPath($pyHome).TrimEnd("\") } catch { return "foreign" }
    $b = [IO.Path]::GetFullPath($RuntimeDir).TrimEnd("\")
    if (($a -ieq $b) -and ($ver -eq $PythonVersion)) { return "ok" }
    return "foreign"
}
function Assert-NoInstallLinks([string]$Path) {
    # Проверяем компоненты от корня: даже если конечной папки ещё нет, родитель не может вести в другое место.
    $full = [IO.Path]::GetFullPath($Path)
    $current = [IO.Path]::GetPathRoot($full)
    foreach ($part in ($full.Substring($current.Length) -split '\\')) {
        if (-not $part) { continue }
        $current = Join-Path $current $part
        try { $attributes = [IO.File]::GetAttributes($current) }
        catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] { return }
        if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "$current — ссылка (junction/symlink) или другая точка перенаправления. Установщик не пишет через неё."
        }
    }
}

function Get-InstallEnvironment([string]$Program, $Spec) {
    $venv = Join-Path $Program ".venv"
    $runtime = Join-Path $Program "runtime"
    foreach ($relative in @(".venv\pyvenv.cfg", ".venv\Scripts\python.exe", ".venv\Lib\site-packages")) {
        Assert-NoInstallLinks (Join-Path $Program $relative)
    }
    $state = Get-VenvState $venv $runtime $Spec.PythonVersion
    if ($state -eq "foreign") {
        throw "Эта установка перейдёт на Python 3.13 + SQLite 3.54.1 отдельной разовой процедурой, установщик её не меняет: обратитесь к владельцу проекта."
    }
    foreach ($relative in @("runtime\python.exe", "runtime\DLLs\sqlite3.dll", "runtime\runtime-info.json",
                            "runtime.new", "cache\runtime-dl", "cache\pip", "cache\huggingface", "cache\torch")) {
        Assert-NoInstallLinks (Join-Path $Program $relative)
    }
    $downloads = Join-Path $Program "cache\runtime-dl"
    foreach ($name in @("python.$($Spec.PythonVersion).nupkg", [IO.Path]::GetFileName(([Uri]$Spec.SqliteUrl).AbsolutePath))) {
        Assert-NoInstallLinks (Join-Path $downloads $name)
    }
    if ($state -eq "ok" -or (Test-Path -LiteralPath $runtime)) {
        $entryPython = if ($state -eq "ok") { Join-Path $venv "Scripts\python.exe" } else { Join-Path $runtime "python.exe" }
        if (-not (Test-RuntimeOk $runtime $Spec $entryPython)) {
            throw "Частный Python или его .venv в $Program не прошли проверку версий и DLL SQLite. Установщик их не заменяет."
        }
    }
    return $state
}

function Initialize-PrivateRuntime([string]$RuntimeDir, [string]$DownloadDir, $Spec) {
    if (Test-Path -LiteralPath $RuntimeDir) { return $false } # уже проверен до записи
    Build-PrivateRuntime "$RuntimeDir.new" $DownloadDir $Spec
    try { [IO.Directory]::Move("$RuntimeDir.new", $RuntimeDir) }
    catch {
        Remove-DirNoFollow "$RuntimeDir.new"
        throw
    }
    return $true
}

function Initialize-PrivateVenv([string]$VenvDir, [string]$RuntimePy, [string]$State) {
    if ($State -eq "missing") {
        if (Test-Path -LiteralPath $VenvDir) { throw "Папка $VenvDir появилась во время установки; она оставлена на месте." }
        & $RuntimePy -I -B -m venv $VenvDir | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "Не удалось создать .venv (код $LASTEXITCODE)." }
    }
}
# ---------- где лежит конфиг приложения ИИ-агента (обычная установка или из Microsoft Store) ----------
function Find-ClaudeConfig {
    # Claude Desktop из Microsoft Store (с версии ~3.1623) читает настройки из
    #   %LOCALAPPDATA%\Claude-Data\claude_<id>\claude_desktop_config.json
    # Обычная установка — из %APPDATA%\Claude\claude_desktop_config.json. Пишем во все существующие места.
    $result = @()
    $dataRoot = Join-Path $env:LOCALAPPDATA "Claude-Data"
    $msix = Get-ChildItem $dataRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^claude_[a-z0-9]+$' }
    foreach ($d in $msix) { $result += (Join-Path $d.FullName "claude_desktop_config.json") }
    $std = Join-Path $env:APPDATA "Claude\claude_desktop_config.json"
    if ((Test-Path $std) -or -not $result) { $result += $std }
    return @($result | Select-Object -Unique)
}

# Прошлая версия установщика могла по ошибке создать файл в корне Claude-Data. Файл (и его резервные копии
# *.bak-*) удаляется, только если в нём один ключ mcpServers и в нём ровно одна запись — этой программы; пустой или
# null-объект, другие серверы и другие ключи, нечитаемый файл и копии с чужим содержимым не трогаются (в выводе
# сказано, что оставлено). Вызывается в шаге 3 после подготовки runtime: отказ раньше не удаляет ничего.
function Test-OnlyOurServer([string]$Path, [string]$ServerName) {
    try {
        $j = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
        $keys = @($j.PSObject.Properties.Name)
        if ($keys.Count -ne 1 -or $keys[0] -ne "mcpServers" -or -not $j.mcpServers) { return $false }
        $servers = @($j.mcpServers.PSObject.Properties | ForEach-Object { $_.Name })
        return ($servers.Count -eq 1 -and $servers[0] -ceq $ServerName)
    } catch { return $false }
}
function Remove-StrayClaudeConfig([string]$Stray, [string]$ServerName) {
    if (-not (Test-Path -LiteralPath $Stray -PathType Leaf)) { return }
    $folder = Split-Path $Stray -Parent
    $copies = @(Get-ChildItem -LiteralPath $folder -File -Filter ((Split-Path $Stray -Leaf) + ".bak-*") -ErrorAction SilentlyContinue)
    if (-not (Test-OnlyOurServer $Stray $ServerName)) {
        Write-Host "  файл настроек $Stray оставлен: в нём не только запись $ServerName (или он не читается); его резервные копии тоже оставлены" -ForegroundColor DarkGray
        return
    }
    Remove-Item -LiteralPath $Stray -Force
    Write-Host "  удалён лишний файл настроек $Stray (в нём была только запись $ServerName)" -ForegroundColor DarkGray
    foreach ($copy in $copies) {
        if (Test-OnlyOurServer $copy.FullName $ServerName) { Remove-Item -LiteralPath $copy.FullName -Force -ErrorAction SilentlyContinue }
        else { Write-Host "  резервная копия $($copy.FullName) оставлена: в ней не только запись $ServerName" -ForegroundColor DarkGray }
    }
}

function Edit-ClaudeConfig($path, [scriptblock]$change) {
    $dir = Split-Path $path
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $cfg = [pscustomobject]@{}
    if (Test-Path $path) {
        $raw = Get-Content $path -Raw -Encoding UTF8
        if ($raw -and $raw.Trim()) {
            try { $cfg = $raw | ConvertFrom-Json } catch { Fail "Не читается $path (ошибка в JSON). Исправьте файл или запустите с -SkipClaudeConfig." }
        }
        $backup = "$path.bak-" + (Get-Date -Format "yyyyMMdd-HHmmss")
        Copy-Item $path $backup
        Write-Host "  резервная копия настроек: $backup" -ForegroundColor DarkGray
    }
    if (-not ($cfg.PSObject.Properties.Name -contains "mcpServers")) {
        $cfg | Add-Member -NotePropertyName mcpServers -NotePropertyValue ([pscustomobject]@{})
    }
    & $change $cfg.mcpServers
    WriteUtf8NoBom $path ($cfg | ConvertTo-Json -Depth 32)
}

# ---------- поиск существующей установки ----------
if (-not $Target) {
    $Target = Join-Path $env:LOCALAPPDATA $Name
    foreach ($cp in (Find-ClaudeConfig)) {
        if (Test-Path $cp) {
            try {
                $c = Get-Content $cp -Raw -Encoding UTF8 | ConvertFrom-Json
                $srv = $c.mcpServers.$Name
                if ($srv -and $srv.args) { $Target = Split-Path ([string]$srv.args[0]) }
                if ($srv -and $srv.env -and $srv.env.RUS_TRANSCRIBER_DATA -and -not $DataDir) { $DataDir = [string]$srv.env.RUS_TRANSCRIBER_DATA }
            } catch { }
        }
    }
}
$Target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Target).TrimEnd("\")
# папка данных: параметр -DataDir -> уже записанная в настройках приложения ИИ-агента -> %APPDATA%\rus-transcriber-data
if (-not $DataDir) { $DataDir = Join-Path $env:APPDATA "$Name-data" }
$DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir).TrimEnd("\")
if ($DataDir -eq $Target -or $DataDir.StartsWith($Target + "\", [StringComparison]::OrdinalIgnoreCase)) {
    Fail "Папка данных ($DataDir) не может лежать внутри папки программы ($Target): при обновлении она бы потерялась. Укажите другую через -DataDir."
}
if ($AcceptanceCopyOnly) {
    # Режим приёмки работает только в изолированной папке, помеченной файлом-меткой. Фиксированного
    # пути нет: такая папка создаётся во временной папке на любом компьютере (тест, self_check, CI).
    $markerName = "rus-transcriber-acceptance.sandbox"
    $Target = [IO.Path]::GetFullPath($Target).TrimEnd("\")
    $DataDir = [IO.Path]::GetFullPath($DataDir).TrimEnd("\")
    function Test-Inside([string]$path, [string]$root) {
        return $path.StartsWith($root.TrimEnd("\") + "\", [StringComparison]::OrdinalIgnoreCase)
    }
    function Test-Overlap([string]$a, [string]$b) {
        return ($a -ieq $b) -or (Test-Inside $a $b) -or (Test-Inside $b $a)
    }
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
    if ($Target.StartsWith($DataDir + "\", [StringComparison]::OrdinalIgnoreCase) -or
        $DataDir.StartsWith($Target + "\", [StringComparison]::OrdinalIgnoreCase)) {
        Fail "Папки program и data в режиме приёмки должны быть раздельными."
    }
}

# ================================ УДАЛЕНИЕ ================================
if ($Uninstall) {
    # --- запуск из папки программы: продолжить из временной копии, чтобы не удалять работающий скрипт ---
    if ($PSCommandPath -and $PSCommandPath.StartsWith($Target + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        $copy = Join-Path $env:TEMP ("$Name-uninstall-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".ps1")
        Copy-Item $PSCommandPath $copy -Force
        $argsList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $copy, "-Uninstall",
                      "-Target", $Target, "-DataDir", $DataDir)
        if ($Yes) { $argsList += "-Yes" }
        if ($RemoveData) { $argsList += "-RemoveData" }
        if ($KeepData) { $argsList += "-KeepData" }
        if ($RemoveConfigBackups) { $argsList += "-RemoveConfigBackups" }
        $shell = (Get-Process -Id $PID).Path
        & $shell @argsList
        exit $LASTEXITCODE
    }
    if ($RemoveData -and $KeepData) { Fail "Укажите что-то одно: -RemoveData или -KeepData." }
    # Папка программы с .git — это рабочая копия разработки: удаление стёрло бы незакоммиченную работу.
    if (Test-Path -LiteralPath (Join-Path $Target ".git")) {
        Fail ("В папке программы есть .git: $Target — это рабочая копия разработки, а не только установка.`n" +
              "Удаление не начато, ничего не изменено. Сначала перенесите разработку в отдельный клон " +
              "и убедитесь, что вся работа закоммичена и отправлена; затем уберите .git из папки программы.")
    }
    # Аудиозаписи, стенограммы, конспекты и базы с ними не удаляются никогда, даже внутри папок программы и данных.
    $AudioExt = @(".mp3", ".wav", ".m4a", ".ogg", ".oga", ".opus", ".flac", ".aac", ".wma", ".webm",
                  ".mp4", ".m4v", ".mkv", ".mov", ".avi", ".amr", ".3gp")
    function Test-UserItem($item, [string[]]$extraNames) {
        $n = $item.Name.ToLowerInvariant()
        if ($item.PSIsContainer) {
            if ($n.EndsWith(".rus-transcriber") -or $n.EndsWith(".review")) { return $true }
        } else {
            if ($AudioExt -contains $item.Extension.ToLowerInvariant()) { return $true }
            foreach ($suffix in @(".transcript.md", ".transcript.json", ".conspect.md", ".conspect.json",
                                  ".sqlite3", ".sqlite3-wal", ".sqlite3-shm")) {
                if ($n.EndsWith($suffix)) { return $true }
            }
        }
        foreach ($pattern in $extraNames) { if ($n -like $pattern) { return $true } }
        return $false
    }
    # Ищет файлы пользователя под $root, не заходя в ссылки (junction/symlink) и в $skipTop (окружение, кэши).
    function Find-UserItems($root, [string[]]$skipTop, [string[]]$extraTop) {
        $found = New-Object System.Collections.ArrayList
        $stack = New-Object System.Collections.Stack
        $stack.Push($root)
        while ($stack.Count) {
            $dir = $stack.Pop()
            foreach ($item in @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue)) {
                $top = ($dir -eq $root)
                if ($top -and ($skipTop -contains $item.Name)) {
                    if ($item.Name -eq "cache" -and $item.PSIsContainer -and -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                        foreach ($name in @("program-backup", "pip-freeze")) {
                            $old = Get-Item -LiteralPath (Join-Path $item.FullName $name) -Force -ErrorAction SilentlyContinue
                            if ($old) { [void]$found.Add($old.FullName) }
                        }
                    }
                    continue
                }
                $extra = @(); if ($top) { $extra = $extraTop }
                if (Test-UserItem $item $extra) { [void]$found.Add($item.FullName); continue }
                if ($item.PSIsContainer -and -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                    $stack.Push($item.FullName)
                }
            }
        }
        return ,$found
    }
    # Удаляет дерево, не переходя по ссылкам: ссылка удаляется сама, её цель не трогается.
    function Remove-Tree($path) {
        $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        if (-not $item) { return }
        if (-not $item.PSIsContainer) {
            $item.Attributes = $item.Attributes -band (-bnot [IO.FileAttributes]::ReadOnly)
            [IO.File]::Delete($item.FullName); return
        }
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { [IO.Directory]::Delete($item.FullName); return }
        try { [IO.Directory]::Delete($item.FullName, $true); return } catch { }
        foreach ($child in @(Get-ChildItem -LiteralPath $item.FullName -Force)) { Remove-Tree $child.FullName }
        [IO.Directory]::Delete($item.FullName)
    }
    # Удаляет содержимое $root, кроме найденных файлов пользователя; возвращает список сохранённого.
    function Remove-ExceptUser($root, [string[]]$skipTop, [string[]]$extraTop) {
        $keep = Find-UserItems $root $skipTop $extraTop
        $failed = New-Object System.Collections.ArrayList
        function Sweep($dir) {
            foreach ($item in @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue)) {
                $p = $item.FullName
                if ($keep -contains $p) { continue }
                $holdsUser = $false
                foreach ($k in $keep) { if ($k.StartsWith($p + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { $holdsUser = $true; break } }
                if ($holdsUser) { Sweep $p; continue }
                try { Remove-Tree $p } catch { [void]$failed.Add($p) }
            }
            if ($dir -ne $root -and -not @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue)) {
                try { [IO.Directory]::Delete($dir) } catch { }
            }
        }
        Sweep $root
        if (-not $keep.Count -and -not $failed.Count) { try { [IO.Directory]::Delete($root) } catch { } }
        return @{ kept = $keep; failed = $failed }
    }
    function Ask-YesNo($question, [bool]$defaultYes) {
        $hint = "(y/N)"; if ($defaultYes) { $hint = "(Y/n)" }
        $ans = Read-Host "$question $hint"
        if (-not $ans) { return $defaultYes }
        return ($ans -match '^(y|д)')
    }

    $programFound = Test-Path (Join-Path $Target "server.py")
    $configs = @(Find-ClaudeConfig | Where-Object { Test-Path $_ })
    $withEntry = @(); $badConfigs = @()
    foreach ($cp in $configs) {
        try {
            $c = Get-Content $cp -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($c.mcpServers -and ($c.mcpServers.PSObject.Properties.Name -contains $Name)) { $withEntry += $cp }
        } catch { $badConfigs += $cp }
    }
    if ($badConfigs) {
        Fail ("Не читается файл настроек ИИ-агента (ошибка в JSON): $($badConfigs -join ', ')`n" +
              "Исправьте его или восстановите из резервной копии рядом (*.bak-*). Ничего не изменено.")
    }
    $backupsBefore = @($configs | ForEach-Object { Get-ChildItem "$_.bak-*" -ErrorAction SilentlyContinue })

    Write-Host "Удаление $Name" -ForegroundColor Yellow
    # --- 1. программа не должна работать: иначе файлы заняты и удаление пройдёт наполовину ---
    while ($programFound) {
        $running = Get-ProgramProcesses $Target
        if (-not $running) { break }
        Write-Host "Программа сейчас работает (её запустило приложение ИИ-агента или идёт обработка записи):" -ForegroundColor Yellow
        $running | ForEach-Object { Write-Host ("  {0} (PID {1})" -f $_.Name, $_.ProcessId) }
        Write-Host "Полностью закройте приложение ИИ-агента (например, Claude Desktop: значок в трее → Quit) и дождитесь окончания обработки."
        if ($nonInteractive) { Fail "Удаление не начато: программа работает. Ничего не изменено." }
        $ans = Read-Host "Нажмите Enter, когда закроете, или введите q, чтобы выйти без изменений"
        if ($ans -match '^(q|й)') { Write-Host "Удаление отменено, ничего не изменено."; exit 0 }
    }

    # --- 2. что будет сделано ---
    Write-Host ""
    Write-Host "Что будет удалено (с вашего подтверждения):" -ForegroundColor Cyan
    if ($programFound) {
        Write-Host "  • программа: $Target — код, окружение, модели и кэши (кроме старых резервов)"
        foreach ($cp in $withEntry) { Write-Host "  • запись программы (и токен Hugging Face) в настройках ИИ-агента: $cp" }
    } else {
        Write-Host "  • программа в $Target не найдена — удалять нечего"
    }
    if (Test-Path $DataDir) {
        Write-Host "  • служебные данные программы (спрошу отдельно): $DataDir"
        Write-Host "    голосовые профили и словари групп, настройки и результаты теста скорости, журналы задач"
    }
    if ($backupsBefore) {
        Write-Host "  • резервные копии настроек ИИ-агента, сделанные установщиком (спрошу отдельно): $($backupsBefore.Count) шт.; в них есть токен Hugging Face"
    }
    Write-Host "Что не удаляется никогда:" -ForegroundColor Cyan
    Write-Host "  • ваши аудиозаписи, стенограммы и конспекты в папках программы и данных; .venv и кэш моделей считаются служебными"
    Write-Host "  • база state.sqlite3 в папке данных (в ней хранятся стенограммы и конспекты), резервные копии и архивы выгрузки"
    Write-Host "  • частный Python (runtime), незавершённая сборка runtime.new и старые папки резервов внутри папки программы"
    Write-Host "  • системные Python и ffmpeg (ими могут пользоваться другие программы)"
    Write-Host ""

    $removed = @(); $kept = @(); $failed = @()
    # --- 3. программа (по Enter — да) ---
    if ($programFound) {
        if ($Yes) { $doProgram = $true }
        elseif ($nonInteractive) { Fail "Нужно подтверждение. Для удаления без вопросов: -Yes, данные: -RemoveData или -KeepData. Ничего не изменено." }
        else { $doProgram = Ask-YesNo "Удалить программу и убрать её из настроек ИИ-агента?" $true }
        if ($doProgram) {
            foreach ($cp in $withEntry) {
                Edit-ClaudeConfig $cp { param($s) $s.PSObject.Properties.Remove($Name) }
                $removed += "запись в настройках ИИ-агента: $cp"
            }
            $r = Remove-ExceptUser $Target @(".venv", "cache") @(
                "runtime", "runtime.new", "runtime.bak-*", ".venv.bak-*", ".venv.failed-*", "backup*", "_backup*")
            $kept += $r.kept; $failed += $r.failed
            $removed += "программа: $Target"
        } else { Write-Host "  программа оставлена" }
    }
    # --- 4. служебные данные (по Enter — нет) ---
    if (Test-Path $DataDir) {
        if ($RemoveData) { $doData = $true }
        elseif ($KeepData -or $nonInteractive) { $doData = $false }
        else {
            Write-Host "Служебные данные программы: $DataDir" -ForegroundColor Yellow
            Write-Host "  голосовые профили участников, словари групп, настройки, журналы задач. Аудиозаписи, стенограммы,"
            Write-Host "  конспекты, база state.sqlite3, резервные копии и архивы выгрузки останутся на месте."
            $doData = Ask-YesNo "Удалить служебные данные? Это нельзя отменить." $false
        }
        if ($doData) {
            $r = Remove-ExceptUser $DataDir @() @("exports", "_backup*", "_deleted")
            $kept += $r.kept; $failed += $r.failed
            $removed += "служебные данные: $DataDir"
        } else { Write-Host "  служебные данные оставлены: $DataDir" }
    }
    # --- 5. резервные копии настроек ИИ-агента с токеном (по Enter — нет) ---
    $backups = @($configs | ForEach-Object { Get-ChildItem "$_.bak-*" -ErrorAction SilentlyContinue })
    if ($backups) {
        if ($RemoveConfigBackups) { $doBackups = $true }
        elseif ($nonInteractive) { $doBackups = $false }
        else {
            Write-Host "Резервные копии настроек ИИ-агента ($($backups.Count) шт.) содержат токен Hugging Face и прежние настройки:" -ForegroundColor Yellow
            $backups | Select-Object -First 5 | ForEach-Object { Write-Host "  $($_.FullName)" }
            $doBackups = Ask-YesNo "Удалить эти резервные копии?" $false
        }
        if ($doBackups) {
            foreach ($b in $backups) {
                try { Remove-Item -LiteralPath $b.FullName -Force -ErrorAction Stop; $removed += "резервная копия настроек: $($b.FullName)" }
                catch { $failed += $b.FullName }
            }
        } else { Write-Host "  резервные копии настроек оставлены" }
    }

    # --- 6. итог ---
    Write-Host ""
    Write-Host "Итог удаления" -ForegroundColor Cyan
    if ($removed) { $removed | ForEach-Object { Write-Host "  удалено: $_" } } else { Write-Host "  ничего не удалено" }
    if ($kept) {
        Write-Host "  сохранены ваши файлы ($($kept.Count)), папки вокруг них оставлены:" -ForegroundColor Green
        $kept | Select-Object -First 20 | ForEach-Object { Write-Host "    $_" }
        if ($kept.Count -gt 20) { Write-Host "    … и ещё $($kept.Count - 20)" }
    }
    if ($failed) {
        Write-Host "  не удалось удалить ($($failed.Count)) — файлы заняты или нет прав; удалите вручную после перезагрузки:" -ForegroundColor Red
        $failed | Select-Object -First 20 | ForEach-Object { Write-Host "    $_" }
    }
    Write-Host "  не затрагивались: аудиозаписи и результаты рядом с ними, системный Python, ffmpeg"
    if ($removed -match "настройках ИИ-агента") { Write-Host "Перезапустите приложение ИИ-агента (например, Claude Desktop)." }
    $tempPrefix = Join-Path $env:TEMP "$Name-uninstall-"
    if ($PSCommandPath -and $PSCommandPath.StartsWith($tempPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
    }
    if ($failed) { exit 1 }
    exit 0
}
# ================================ УСТАНОВКА ================================
Write-Host "Установка $Name в: $Target" -ForegroundColor Green
# Установка поверх чужой рабочей копии Git смешала бы программу и разработку (и перезаписала бы файлы клона).
if ($Source -ne $Target -and (Test-Path -LiteralPath (Join-Path $Target ".git"))) {
    Fail ("В папке установки есть .git: $Target — это рабочая копия разработки.`n" +
          "Установка не начата. Держите разработку в отдельном клоне, а программу ставьте в папку без .git " +
          "(подробности: docs/development-and-installation.md).")
}

# ---------- перед изменениями: что ставится и не занята ли программа ----------
$isUpdate = Test-Path -LiteralPath (Join-Path $Target "server.py")
$runtimeDir = Join-Path $Target "runtime"
$runtimePy = Join-Path $runtimeDir "python.exe"
$venvDir = Join-Path $Target ".venv"
$runtimeDownloads = Join-Path $Target "cache\runtime-dl"
$runtimeBuilt = $false
if (-not $AcceptanceCopyOnly) {
    try {
        $venvState = Get-InstallEnvironment $Target $RuntimeSpec
        Assert-NoInstallLinks $DataDir
        if ($Target.StartsWith($DataDir + "\", [StringComparison]::OrdinalIgnoreCase)) {
            throw "Папка программы не может лежать внутри папки данных ($DataDir)."
        }
    } catch { Fail $_.Exception.Message }
    $srcVer = Get-ServerVersion $Source
    if ($Source -eq $Target) { $from = "запуск из папки программы" }
    elseif ($isUpdate) { $from = "сейчас установлена " + $(if ($oldVer = Get-ServerVersion $Target) { $oldVer } else { "версия неизвестна" }) }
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
            if ($AllowRunningServer) {
                Write-Host "  сервер программы работает — продолжаю (-AllowRunningServer); после обновления перезапустите приложение ИИ-агента" -ForegroundColor Yellow
                break
            }
            Write-Host "Программа сейчас работает (её запустило приложение ИИ-агента):" -ForegroundColor Yellow
            $split.other | ForEach-Object { Write-Host ("  {0} (PID {1})" -f $_.Name, $_.ProcessId) }
            Write-Host "Полностью закройте приложение ИИ-агента (например, Claude Desktop: значок в трее → Quit)."
            if ($nonInteractive) {
                Fail ("Обновление не начато: программа работает. Ничего не изменено. Закройте приложение ИИ-агента " +
                      "или, если обработки нет и можно перезапустить его после обновления, добавьте -AllowRunningServer.")
            }
        }
        $ans = Read-Host "Нажмите Enter, когда закроете, или введите q, чтобы выйти без изменений"
        if ($ans -match '^(q|й)') { Write-Host "Обновление отменено, ничего не изменено."; exit 0 }
    }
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
    if ($od -and $Target.StartsWith($od, [StringComparison]::OrdinalIgnoreCase)) {
        Fail "Папка внутри OneDrive ($od). Синхронизация сломает окружение Python. Выберите другое место."
    }
}
$drive = (Split-Path -Qualifier $Target) + "\"
$free = (Get-PSDrive ($drive.Substring(0,1))).Free / 1GB
Write-Host ("  свободно на {0} {1:N1} ГБ (нужно около 8)" -f $drive, $free)
if ($free -lt 8) { Fail "Мало места. Освободите диск или укажите -Target на другом диске." }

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

Step "3/11" "Папка программы, права доступа и частный Python $($RuntimeSpec.PythonVersion) с SQLite $($RuntimeSpec.SqliteVersion)"
New-Item -ItemType Directory -Path $Target -Force | Out-Null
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
    Write-Host "  runtime: $runtimeDir (NuGet python $($RuntimeSpec.PythonVersion), sqlite3.dll $($RuntimeSpec.SqliteVersion) с sqlite.org)"
    try { $runtimeBuilt = Initialize-PrivateRuntime $runtimeDir $runtimeDownloads $RuntimeSpec }
    catch { Fail "Не удалось подготовить частный Python: $($_.Exception.Message)" }
    if ($runtimeBuilt) {
        Write-Host "  готово: Python $($RuntimeSpec.PythonVersion), SQLite $($RuntimeSpec.SqliteVersion)" -ForegroundColor Green
    } else {
        Write-Host "  уже стоит и проверен (версии и хэш sqlite3.dll совпадают)" -ForegroundColor Green
    }
}
if (-not $AcceptanceCopyOnly) { Remove-StrayClaudeConfig (Join-Path $env:LOCALAPPDATA "Claude-Data\claude_desktop_config.json") $Name }

Step "4/11" "Копирование файлов программы"
# buildinfo.py работает только на стандартной библиотеке: берётся Python из runtime (в режиме приёмки runtime нет — python из PATH).
$manifestPython = $null
if (Test-Path -LiteralPath $runtimePy) { $manifestPython = $runtimePy }
if (-not $manifestPython) { $manifestPython = (Get-Command python -ErrorAction Stop).Source }
if ($Source -ne $Target) {
    # Файлы программы в корне — по маске (*.py, *.html, *.tsv, плюс README.md и install.ps1):
    # правило одно, в buildinfo.py, новый модуль вписывать сюда не нужно. Имена только ASCII,
    # поэтому разбор вывода не зависит от кодировки консоли. Ссылка с таким именем — отказ до копирования.
    $rootFiles = @(& $manifestPython -B (Join-Path $Source "buildinfo.py") --source $Source --target $Target --list-root |
        ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ })
    if ($LASTEXITCODE -ne 0 -or -not $rootFiles.Count -or
        @($rootFiles | Where-Object { $_ -notmatch '^[A-Za-z0-9_][A-Za-z0-9_.-]*$' }).Count) {
        Fail "Не удалось составить список файлов программы в $Source (ссылка вместо файла или файлов нет). Файлы программы не скопированы."
    }
    # Что обновление могло бы убрать, — до любых изменений. Список составляет buildinfo.py по прежнему
    # build-info.json: «устаревшие» — файлы, которые ставила прежняя сборка, их нет в новой и они не
    # менялись (хэш совпадает); остальные лишние файлы только показываются. Удаляется ровно показанный
    # здесь список (его же получает buildinfo.py при удалении). Сбой составления списка — установка не начата.
    $stale = $null
    $staleText = @(& $manifestPython -B (Join-Path $Source "buildinfo.py") --source $Source --target $Target --stale-report)
    if ($LASTEXITCODE -eq 0 -and $staleText.Count) {
        try { $stale = ($staleText -join "`n") | ConvertFrom-Json } catch { $stale = $null }
    }
    if (-not $stale) {
        Fail "Не удалось составить список файлов установленной копии (buildinfo.py --stale-report). Установка не начата, ничего не изменено."
    }
    # Ссылка (junction/symlink) в tools/tests/examples/docs: копирование писало бы сквозь неё в чужую папку.
    # Прежний установщик стирал такие папки целиком; теперь они не стираются, поэтому отказ до копирования.
    $linkList = @($stale.links)
    if ($linkList.Count) {
        Write-Host "  в папке программы есть ссылки (junction/symlink) или файлы-заглушки облачных папок (например, OneDrive: «только в облаке») в местах, куда пишет обновление ($($linkList.Count)):" -ForegroundColor Red
        Show-FileList $linkList -All
        Fail ("Установка не начата, ничего не изменено. Копирование писало бы сквозь ссылки в другие папки. " +
              "Уберите ссылки (удаляйте саму ссылку, не её содержимое) или замените их обычными папками; файлы-заглушки облачной папки (OneDrive) сделайте доступными на этом компьютере или держите папку программы вне облачной папки; затем запустите снова.")
    }
    $pruneStale = $false; $pruneExtra = $false
    if ($stale) {
        $goneList = @($stale.stale); $changedList = @($stale.modified)
        $unknownList = @($stale.unknown); $rootList = @($stale.root_unknown)
        if ($goneList.Count) {
            if ($KeepStaleFiles) {
                Write-Host "  устаревшие файлы прежней сборки ($($goneList.Count)): были в её build-info.json, в новой версии их нет, после установки не менялись — оставлены (-KeepStaleFiles):" -ForegroundColor Yellow
                Show-FileList $goneList -All
            } else {
                Write-Host "  устаревшие файлы прежней сборки ($($goneList.Count)): они были в её build-info.json, в новой версии их нет, после установки не менялись — будут удалены (чтобы оставить: -KeepStaleFiles):" -ForegroundColor Yellow
                Show-FileList $goneList -All
                $pruneStale = $true
            }
        } elseif (-not $stale.manifest) {
            Write-Host "  прежнего build-info.json нет (или он не читается): какие файлы ставила прежняя сборка, неизвестно — устаревшие файлы автоматически не удаляются (лишние в tools/tests/examples удаляет только -ExtraFiles Delete или ответ «да»)" -ForegroundColor DarkGray
        }
        if ($changedList.Count) {
            Write-Host "  файлы прежней сборки, которых нет в новой версии, но вы их изменили — оставлены ($($changedList.Count)):" -ForegroundColor Yellow
            Show-FileList $changedList
        }
        if ($rootList.Count) {
            Write-Host "  в корне папки программы есть файлы, которых нет в новой версии и которых прежняя сборка не ставила — оставлены, установщик их не удаляет ($($rootList.Count)):" -ForegroundColor Yellow
            Show-FileList $rootList
        }
        if ($unknownList.Count) {
            $extraMode = Get-ExtraFilesMode $ExtraFiles $nonInteractive
            if ($extraMode -ne "Keep") {
                Write-Host "  в папках tools/tests/examples есть файлы, которых нет в комплекте программы и которых прежняя сборка не ставила ($($unknownList.Count)):" -ForegroundColor Yellow
                Show-FileList $unknownList -All
                Write-Host "  возможно, это ваши файлы; если это старые тесты, они попадут в самопроверку (self_check)" -ForegroundColor Yellow
            }
            if ($extraMode -eq "Ask") {
                $ans = Read-Host "  Удалить эти файлы? y или да — удалить, Enter или n — оставить (y/N)"
                $extraMode = Get-ExtraFilesAnswer $ans
            }
            if ($extraMode -eq "Delete") { $pruneExtra = $true; Write-Host "  будут удалены (-ExtraFiles Delete или ответ y)" -ForegroundColor Yellow }
            elseif ($extraMode -eq "Keep") { Write-Host "  файлов в tools/tests/examples, которых нет в комплекте, оставлено: $($unknownList.Count) (-ExtraFiles Keep или ответ n)" -ForegroundColor DarkGray }
            else { Write-Host "  файлы оставлены; чтобы удалить: -ExtraFiles Delete" -ForegroundColor DarkGray }
        }
    }
    Sync-NameCase $Source $Target -Only $rootFiles
    foreach ($f in $rootFiles) {
        Copy-Checked (Join-Path $Source $f) (Join-Path $Target $f) -Literal
    }
    $docsTarget = Join-Path $Target "docs"
    New-Item -ItemType Directory -Path $docsTarget -Force | Out-Null
    Copy-Checked (Join-Path $Source "docs\model-download-certificate.md") (Join-Path $docsTarget "model-download-certificate.md")
    Copy-Checked (Join-Path $Source "docs\2026-11-17-p3-workflow-handoff.md") (Join-Path $docsTarget "2026-11-17-p3-workflow-handoff.md")
    Copy-Checked (Join-Path $Source "docs\2026-11-17-p4-opencode-openai-handoff.md") (Join-Path $docsTarget "2026-11-17-p4-opencode-openai-handoff.md")
    Copy-Checked (Join-Path $Source "docs\2026-11-17-p5-screen-handoff.md") (Join-Path $docsTarget "2026-11-17-p5-screen-handoff.md")
    Copy-Checked (Join-Path $Source "docs\guide-install.md") (Join-Path $docsTarget "guide-install.md")
    Copy-Checked (Join-Path $Source "docs\guide-usage.md") (Join-Path $docsTarget "guide-usage.md")
    Copy-Checked (Join-Path $Source "docs\guide-processing.md") (Join-Path $docsTarget "guide-processing.md")
    Copy-Checked (Join-Path $Source "docs\guide-cards.md") (Join-Path $docsTarget "guide-cards.md")
    Copy-Checked (Join-Path $Source "docs\guide-voices.md") (Join-Path $docsTarget "guide-voices.md")
    Copy-Checked (Join-Path $Source "docs\guide-data.md") (Join-Path $docsTarget "guide-data.md")
    Copy-Checked (Join-Path $Source "docs\guide-settings.md") (Join-Path $docsTarget "guide-settings.md")
    Copy-Checked (Join-Path $Source "docs\guide-tests.md") (Join-Path $docsTarget "guide-tests.md")
    Copy-Checked (Join-Path $Source "docs\guide-mcp-clients.md") (Join-Path $docsTarget "guide-mcp-clients.md")
    # tools — проверка качества и check_repo.py; tests — для самопроверки (self_check);
    # examples — вымышленный пример группы. Это копии комплекта программы: файлы комплекта
    # перезаписываются поверх. Папки целиком установщик не удаляет: лишнее убирается только
    # по списку (см. выше) и только файлами, без перехода по ссылкам.
    foreach ($sub in @("tools", "tests", "examples")) {
        $sd = Join-Path $Source $sub
        if (-not (Test-Path $sd)) { continue }
        $dd = Join-Path $Target $sub
        New-Item -ItemType Directory -Path $dd -Force | Out-Null
        Sync-NameCase $sd $dd
        Copy-Tree $sd $dd
    }
    # Удаление по показанному списку: buildinfo.py получает его на входе, пересчитывает кандидатов и удаляет
    # только пересечение (имя, появившееся после копирования, не удаляется), проверяет каждое имя, удаляет
    # только обычные файлы внутри папки программы и не заходит в ссылки (junction/symlink).
    # После любой ошибки копирования ничего не удаляется. Список передаётся файлом без BOM: через конвейер
    # Windows PowerShell 5.1 в консоли с кодовой страницей 65001 дописывает BOM в начало ввода программы.
    $shownFile = Join-Path ([IO.Path]::GetTempPath()) ("rus-transcriber-shown-" + [guid]::NewGuid().ToString("N") + ".json")
    if ($pruneStale -or $pruneExtra) { WriteUtf8NoBom $shownFile ($staleText -join "`n") }
    foreach ($kind in @(@{ run = $pruneStale; arg = "stale"; what = "устаревших файлов прежней сборки" },
                        @{ run = $pruneExtra; arg = "unknown"; what = "лишних файлов в tools/tests/examples" })) {
        if (-not $kind.run) { continue }
        if ($script:CopyFailed) {
            Write-Host "  удаление $($kind.what) не выполнено: копирование прошло с ошибками (см. выше)" -ForegroundColor Yellow
            $script:InstallProblems += "удаление $($kind.what) не выполнено из-за ошибок копирования"
            continue
        }
        $pruneText = @(& $manifestPython -B (Join-Path $Source "buildinfo.py") --source $Source --target $Target --prune $kind.arg --shown-file $shownFile)
        $pruned = $null
        if ($LASTEXITCODE -eq 0 -and $pruneText.Count) { try { $pruned = ($pruneText -join "`n") | ConvertFrom-Json } catch { $pruned = $null } }
        if (-not $pruned) {
            Write-Host "  не удалось удалить список $($kind.what): ничего не удалено" -ForegroundColor Red
            $script:InstallProblems += "не удалось удалить список $($kind.what)"
            continue
        }
        Write-Host "  удалено $($kind.what): $(@($pruned.removed).Count)" -ForegroundColor Green
        if (@($pruned.failed).Count) {
            Write-Host "  не удалось удалить ($(@($pruned.failed).Count); файл только для чтения, занят или стал ссылкой) — остаются в build-info.json, при следующем обновлении их предложат удалить снова:" -ForegroundColor Yellow
            Show-FileList @($pruned.failed) -All
            $script:InstallProblems += "не удалось удалить $(@($pruned.failed).Count) $($kind.what)"
        }
        if (@($pruned.skipped).Count) {
            Write-Host "  после копирования появились кандидаты, которых человеку не показывали — оставлены ($(@($pruned.skipped).Count)):" -ForegroundColor Yellow
            Show-FileList @($pruned.skipped) -All
        }
        if (@($pruned.gone).Count) {
            Write-Host "  показанные файлы больше не кандидаты (стали частью комплекта или исчезли) — не тронуты ($(@($pruned.gone).Count)):" -ForegroundColor Yellow
            Show-FileList @($pruned.gone) -All
        }
    }
    if (Test-Path -LiteralPath $shownFile) { Remove-Item -LiteralPath $shownFile -Force -ErrorAction SilentlyContinue }
    # данные (профили, словари, настройки, задачи) лежат в папке данных, установщик их не копирует и не трогает
} else { Write-Host "  запуск из папки программы, копировать нечего" }
# Generate provenance from the checked source, not from a nonexistent .git in the installation.
$buildSummary = & $manifestPython -B (Join-Path $Target "buildinfo.py") --source $Source --target $Target
if ($LASTEXITCODE -ne 0) { Fail "Не удалось проверить состав установленной сборки" }
Write-Host "  сборка: $buildSummary"
Set-Location $Target

# все кэши — внутри папки программы
$env:PIP_CACHE_DIR = Join-Path $Target "cache\pip"
$env:HF_HOME       = Join-Path $Target "cache\huggingface"
$env:TORCH_HOME    = Join-Path $Target "cache\torch"

if ($AcceptanceCopyOnly) {
    Write-Host "  режим приёмки: venv, зависимости и HF-проверки пропущены"
} else {
Step "5/11" "Виртуальное окружение"
$py = Join-Path $Target ".venv\Scripts\python.exe"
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
try { Initialize-PrivateVenv $venvDir $runtimePy $venvState }
catch { Fail $_.Exception.Message }
& $py -m pip install --upgrade pip wheel; Check-Pip "pip"

Step "6/11" "PyTorch (процессор), pyannote, GigaAM, MCP"
& $py -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu; Check-Pip "PyTorch"
$step6 = @("pyannote.audio>=4.0", "pytorch-metric-learning==2.9.0", "soundfile", "truststore", "mcp[cli]")
# GigaAM ставится из архива ветки main и тянет обычный onnxruntime, который ниже всё равно заменяется:
# если GigaAM уже стоит, не переустанавливаем (чтобы обновить GigaAM, удалите пакет и запустите установку)
$gigaamVer = (Get-PkgVersions @("gigaam"))["gigaam"]
$gigaamMain = "gigaam @ https://github.com/salute-developers/GigaAM/archive/refs/heads/main.zip"
if ($gigaamVer) { Write-Host "  GigaAM $gigaamVer уже установлен — не переустанавливаю"; & $py -m pip install @step6; Check-Pip "pyannote/GigaAM" }
else { & $py -m pip install @step6 $gigaamMain; Check-Pip "pyannote/GigaAM" }
# pytorch-metric-learning 3.x требует numpy>=2.5.3, а OpenVINO 2025.4.1 — numpy<2.4.0: держим совместимую 2.9.0

Step "7/11" "OpenVINO для видеокарты Arc"
& $py -m pip install "onnx-asr[hub]" "openvino==2025.4.1"; Check-Pip "onnx-asr/OpenVINO"
# onnxruntime, onnxruntime-directml и onnxruntime-openvino дают один и тот же модуль:
# убираем обычные сборки и ставим сборку с OpenVINO последней — только если это нужно
$onnx = Get-OnnxPlan (Get-PkgVersions @("onnxruntime", "onnxruntime-directml", "onnxruntime-gpu", "onnxruntime-openvino")) "1.24.1"
if ($onnx.remove.Count) { & $py -m pip uninstall -y @($onnx.remove) }
if ($onnx.reinstall) {
    & $py -m pip install --force-reinstall --no-deps "onnxruntime-openvino==1.24.1"; Check-Pip "onnxruntime-openvino"
} else { Write-Host "  onnxruntime-openvino 1.24.1 уже установлен, других сборок onnxruntime нет — не переустанавливаю" }
# под Windows модуль OpenVINO в onnxruntime берёт библиотеки из пакета openvino — версии должны совпадать
# (onnxruntime-openvino 1.24.x собран с OpenVINO 2025.4.1; с 2026.x — «ошибка 127» при загрузке)
# проверяем именно версию: одной проверки «import openvino» мало, потому что любая версия импортируется
$ov = & $py -c "import openvino; print(openvino.__version__.split('-')[0])" 2>$null
if ($ov -ne "2025.4.1") {
    Write-Host "  OpenVINO $ov не подходит — ставлю 2025.4.1"
    & $py -m pip install "openvino==2025.4.1"; Check-Pip "OpenVINO 2025.4.1"
} else { Write-Host "  OpenVINO 2025.4.1 — версия подходит" }
# faster-whisper (CTranslate2) — альтернативный движок Whisper, выбирается тестом скорости (bench).
# Ставим с --no-deps: он тянет обычный onnxruntime, взаимно исключаемый с onnxruntime-openvino;
# onnxruntime нужен faster-whisper только для встроенного VAD, который не используется.
# huggingface_hub уже поставлен с pyannote.audio.
& $py -m pip install --no-deps "faster-whisper==1.2.1"; Check-Pip "faster-whisper"
& $py -m pip install "ctranslate2==4.9.0" "tokenizers" "av"; Check-Pip "CT2/tokenizers/av"
# после смены версии OpenVINO сохранённые модели Whisper пересоберутся при первом запуске (это нормально)
# словарь русского языка: свободные ответы в карточках — отличать опечатку от настоящего слова
& $py -m pip install pymorphy3 pymorphy3-dicts-ru; Check-Pip "pymorphy3"
# Окружение должно работать именно на runtime программы: тот же Python и та же SQLite, что закреплены
$venvFacts = Get-RuntimeFacts $py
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

Step "8/11" "База записей"
Write-Host "  установщик не меняет папку данных. Для подготовки базы новой установки запустите отдельно:"
Write-Host ("  `$env:RUS_TRANSCRIBER_DATA='{0}'; & '{1}' '{2}\rt.py' db-init" -f
    $DataDir.Replace("'", "''"), $py.Replace("'", "''"), $Target.Replace("'", "''"))
Step "9/11" "Токен Hugging Face"
if ($isUpdate -or $venvState -eq "ok") {
    Write-Host "  при обновлении сохранённый токен и настройки приложения остаются на месте"
    $SkipClaudeConfig = $true
} elseif (-not $SkipClaudeConfig) {
$savedToken = ""
foreach ($cp in (Find-ClaudeConfig)) {
    if (Test-Path $cp) {
        try {
            $saved = (Get-Content $cp -Raw -Encoding UTF8 | ConvertFrom-Json).mcpServers.$Name
            if ($saved -and $saved.env -and $saved.env.HF_TOKEN -and
                $saved.env.HF_TOKEN -ne "ВСТАВЬТЕ_СЮДА_hf_ТОКЕН") { $savedToken = [string]$saved.env.HF_TOKEN }
        } catch { }
    }
}
$tokenMode = Get-TokenMode $Token ([bool]$KeepSavedToken) $savedToken $nonInteractive
if ($tokenMode -eq "ask") {
    $hint = if ($savedToken) { "Enter — оставить сохранённый токен" } else { "Enter — пропустить" }
    $sec = Read-Host "Вставьте токен Hugging Face (hf_..., тип Read). $hint" -AsSecureString
    if ($sec) { $Token = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)) }
}
$Token = ([string]$Token).Trim()
if ($Token) {
    $h = @{ Authorization = "Bearer $Token" }
    try {
        $who = Invoke-RestMethod "https://huggingface.co/api/whoami-v2" -Headers $h -TimeoutSec 20
        Write-Host "  токен рабочий, пользователь: $($who.name)"
        try {
            Invoke-WebRequest "https://huggingface.co/pyannote/speaker-diarization-community-1/resolve/main/config.yaml" `
                -Headers $h -Method Head -UseBasicParsing -TimeoutSec 20 | Out-Null
            Write-Host "  доступ к pyannote community-1 есть"
        } catch {
            Write-Host ("  нет доступа к модели pyannote: откройте https://huggingface.co/pyannote/speaker-diarization-community-1`n" +
                        "  и примите условия (кнопка вверху страницы), потом всё заработает без переустановки") -ForegroundColor Yellow
        }
    } catch { Write-Host "  токен не принят Hugging Face — проверьте, что скопировали его целиком" -ForegroundColor Yellow }
} elseif ($savedToken) {
    Write-Host "  пропущено: останется сохранённый токен из настроек приложения ИИ-агента" -ForegroundColor DarkGray
} else {
    Write-Host "  пропущено: допишите HF_TOKEN в настройки приложения ИИ-агента позже (см. docs/guide-install.md, шаг 2)" -ForegroundColor Yellow
}
}
}

Step "10/11" "Подключение к приложению ИИ-агента (например, Claude Desktop)"
if ($nonInteractive -and -not $SkipClaudeConfig -and (Get-Process -Name "Claude" -ErrorAction SilentlyContinue)) {
    # без терминала некому закрыть приложение и нажать Enter: раньше здесь был бесконечный цикл
    Write-Host ("  пропущено: приложение ИИ-агента запущено, а терминала нет. Если запись нужна — закройте приложение " +
                "и запустите установщик ещё раз в терминале (или с -SkipClaudeConfig, если запись уже есть)") -ForegroundColor Yellow
    $SkipClaudeConfig = $true
} elseif ($SkipClaudeConfig) {
    Write-Host "  пропущено (-SkipClaudeConfig)"
}
if (-not $SkipClaudeConfig) {
    # Приложение при выходе сохраняет настройки поверх файла и затирает нашу запись,
    # поэтому писать можно только при полностью закрытом приложении.
    while (Get-Process -Name "Claude" -ErrorAction SilentlyContinue) {
        Write-Host "  Приложение ИИ-агента (например, Claude Desktop) запущено. Закройте его полностью: правой кнопкой по значку в трее → Quit (Выход)." -ForegroundColor Yellow
        $null = Read-Host "  Когда закроете, нажмите Enter"
        Start-Sleep -Seconds 2
    }
    $server = Join-Path $Target "server.py"
    $entry = [pscustomobject]@{ command = [string]$py; args = @([string]$server); env = [pscustomobject]@{ HF_TOKEN = $(if ($Token) { $Token } else { "ВСТАВЬТЕ_СЮДА_hf_ТОКЕН" }); RUS_TRANSCRIBER_DATA = [string]$DataDir } }
    foreach ($cp in (Find-ClaudeConfig)) {
        Edit-ClaudeConfig $cp {
            param($s)
            $old = $s.$Name
            $new = $entry | Select-Object command, args, env
            $new.env = $entry.env | Select-Object HF_TOKEN, RUS_TRANSCRIBER_DATA
            if ($old -and $old.env -and $old.env.HF_TOKEN -and $old.env.HF_TOKEN -ne "ВСТАВЬТЕ_СЮДА_hf_ТОКЕН") {
                $new.env.HF_TOKEN = $old.env.HF_TOKEN
            }
            $s | Add-Member -NotePropertyName $Name -NotePropertyValue $new -Force
        }
        $chk = $null
        try { $chk = (Get-Content $cp -Raw -Encoding UTF8 | ConvertFrom-Json).mcpServers.$Name } catch { }
        if ($chk -and ([string]$chk.args[0]) -eq $server) { Write-Host "  записано и проверено: $cp" -ForegroundColor Green }
        else { Fail "Запись в $cp не сохранилась. Пришлите этот файл (без токена) для разбора." }
    }
    Write-Host "  Теперь запустите приложение ИИ-агента (например, Claude Desktop)." -ForegroundColor Yellow
}

if ($AcceptanceCopyOnly) {
    Write-Host "Копирование runtime-файлов для приёмки завершено; зависимости и настройки не менялись."
    if ($script:InstallProblems.Count) {
        Write-Host "Но не всё удалось (код выхода 2):" -ForegroundColor Yellow
        $script:InstallProblems | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
        exit 2
    }
    exit 0
}

# старые кэши от первой версии в профиле можно удалить
$old = @("$env:USERPROFILE\.cache\gigaam", "$env:USERPROFILE\.cache\huggingface") | Where-Object { Test-Path $_ }
if ($old) {
    Write-Host "`nНайдены кэши прошлой установки (их можно удалить, если они не нужны другим программам):" -ForegroundColor DarkGray
    $old | ForEach-Object { Write-Host "  $_" -ForegroundColor DarkGray }
}

Step "11/11" "Самопроверка (тесты в отдельной временной папке, проверка файлов, морфология)"
$selfCheckOk = $true
if ($SkipSelfCheck) {
    Write-Host "  пропущено (-SkipSelfCheck); запустить позже: & '$py' '$Target\selfcheck.py'"
} else {
    # selfcheck.py сам изолирует папку данных и TEMP для тестов; настоящие данные не трогаются
    # «12 мин» — TESTS_TIMEOUT в selfcheck.py (сверяет tests/test_selfcheck.py)
    Write-Host "  идут тесты: обычно несколько минут, предел — 12 мин. Окно не закрывайте, это не зависание"
    $prevEnc = [Console]::OutputEncoding
    $prevUtf8 = $env:PYTHONUTF8; $prevIo = $env:PYTHONIOENCODING
    try {
        [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
        $env:PYTHONUTF8 = "1"; $env:PYTHONIOENCODING = "utf-8"
        $raw = (& $py -B (Join-Path $Target "selfcheck.py") 2>$null) -join "`n"
    } finally {
        [Console]::OutputEncoding = $prevEnc; $env:PYTHONUTF8 = $prevUtf8; $env:PYTHONIOENCODING = $prevIo
    }
    $sc = $null
    try { $sc = $raw | ConvertFrom-Json } catch { }
    if (-not $sc) {
        $selfCheckOk = $false
        Write-Host "  самопроверка не дала результата; запустите вручную: & '$py' '$Target\selfcheck.py'" -ForegroundColor Yellow
    } else {
        $selfCheckOk = [bool]$sc.ok
        $t = $sc.tests
        if ($t -and $t.error) {
            # тесты не запустились или не уложились в предел: чисел нет, причина — текстом
            Write-Host "  самопроверка: $($t.error); запустите вручную: & '$py' '$Target\selfcheck.py'" -ForegroundColor Yellow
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
    $infoPath = Join-Path $runtimeDir "runtime-info.json"
    if ($venvFacts) {
        Assert-NoInstallLinks $infoPath
        $info = if (Test-Path -LiteralPath $infoPath) {
            Get-Content -LiteralPath $infoPath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json
        } else {
            # Ранее подготовленный runtime может не иметь отчёта. Записываем только проверенные факты.
            [pscustomobject]@{ python = $venvFacts.python; sqlite = $venvFacts.sqlite; sqlite_dll_sha256 = $RuntimeSpec.SqliteDllSha256 }
        }
        $last = [ordered]@{
            at = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ss"); python = $venvFacts.python; sqlite = $venvFacts.sqlite
            wal_reset_fixed = $(if (-not $SkipSelfCheck -and $sc -and $sc.runtime) { $sc.runtime.wal_reset_fixed } else { $null })
            selfcheck_ok = $(if ($SkipSelfCheck) { $null } else { [bool]$selfCheckOk })
            build = [string]$buildSummary; runtime_built_now = [bool]$runtimeBuilt
        }
        $info | Add-Member -NotePropertyName last_install -NotePropertyValue ([pscustomobject]$last) -Force
        WriteUtf8NoBom $infoPath (($info | ConvertTo-Json -Depth 4) + "`n")
    }
} catch { Write-Host "  не удалось дописать runtime-info.json: $($_.Exception.Message)" -ForegroundColor DarkGray }

Write-Host "`nГотово. Программа, модели и кэши: $Target" -ForegroundColor Green
Write-Host "Личные данные: $DataDir (установщик их не меняет)" -ForegroundColor Green
Write-Host "Дальше — тест скорости. Попросите ИИ-агента (например, Claude Desktop): «запусти тест скорости на C:\...\запись.mp3»,"
Write-Host "или вручную:  `$env:HF_TOKEN='hf_...'; & '$py' '$Target\bench.py' 'C:\путь\к\записи.mp3'"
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
