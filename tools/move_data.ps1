<#
Переносит данные rus-transcriber из скрытых папок пакета Claude (Store) в обычную папку, по умолчанию
%APPDATA%\rus-transcriber-data. Запускать при ЗАКРЫТОМ Claude Desktop, обычным PowerShell (не из Claude):
    powershell -ExecutionPolicy Bypass -File .\move_data.ps1 -DryRun
    powershell -ExecutionPolicy Bypass -File .\move_data.ps1
    powershell -ExecutionPolicy Bypass -File .\move_data.ps1 -Dest D:\rus-transcriber-data
Копируются только отсутствующие файлы; при расхождении остаётся более новый, второй кладётся в <назначение>\_conflicts\.
Каждый файл проверяется контрольной суммой. Исходная папка затем переименовывается в <имя>.moved-<дата> (не удаляется).
ОТКАЗ ПРИ БАЗЕ SQLite (БД-1б): если в источнике или в назначении есть файл базы (state.sqlite3* с -wal, -shm,
-journal, .incomplete-*, .before-restore-*; любой другой файл *.sqlite* или с заголовком «SQLite format 3»),
скрипт отказывает до любых изменений, в том числе с -DryRun. Базу и резервы переносят только целым набором при
закрытой программе или командами rt.py db-backup / db-restore. Тот же отказ у tools/move_data.py.
Так же, до любых изменений, скрипт отказывает при ссылках и junction внутри источника или назначения, при рабочей
копии Git (.git) и когда источник и назначение вложены друг в друга. Работающую программу скрипт не определяет:
запускать только при закрытой программе.
#>
param([string]$Dest = "", [string[]]$Src = @(), [switch]$DryRun, [switch]$KeepSource)
$ErrorActionPreference = "Stop"
$name = "rus-transcriber-data"
if (-not $Dest) { $Dest = Join-Path $env:APPDATA $name }
if ($Dest -match "\\Packages\\") { throw "Назначение $Dest лежит внутри пакета приложения — выберите обычную папку." }
# Назначение здесь не создаётся: отказ при базе SQLite (ниже) должен прийти до любых изменений.
$destReal = [System.IO.Path]::GetFullPath($Dest).TrimEnd('\')
$cands = @($Src)
foreach ($pkg in Get-ChildItem (Join-Path $env:LOCALAPPDATA "Packages") -Directory -Filter "Claude_*" -ErrorAction SilentlyContinue) {
    $cands += (Join-Path $pkg.FullName "LocalCache\Local\$name")
    $cands += (Join-Path $pkg.FullName "LocalCache\Roaming\$name")
}
$cands += (Join-Path $env:LOCALAPPDATA $name), (Join-Path $env:APPDATA $name), (Join-Path $env:USERPROFILE $name)
$srcs = @(); $seen = @{}
foreach ($c in $cands) {
    if ($c -and (Test-Path $c -PathType Container)) {
        $r = (Resolve-Path $c).Path.TrimEnd('\')
        if ($r -ne $destReal -and -not $seen.ContainsKey($r)) { $seen[$r] = 1; $srcs += $r }
    }
}
if (-not $srcs) { Write-Host "Источников не найдено: переносить нечего."; return }

function Get-SqliteReason($file) {
    $low = $file.Name.ToLowerInvariant()
    if ($low.StartsWith("state.sqlite3")) { return "имя state.sqlite3*" }
    if ($low.Contains(".sqlite") -or $low.EndsWith("-wal") -or $low.EndsWith("-shm") -or $low.EndsWith("-journal") `
            -or $low.Contains(".incomplete-") -or $low.Contains(".before-restore-")) {
        return "имя файла базы или её служебного файла"
    }
    try {
        $stream = [System.IO.File]::Open($file.FullName, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try { $buf = New-Object byte[] 16; $n = $stream.Read($buf, 0, 16) } finally { $stream.Dispose() }
        if ($n -eq 16 -and [System.Text.Encoding]::ASCII.GetString($buf, 0, 15) -eq "SQLite format 3" -and $buf[15] -eq 0) {
            return "заголовок SQLite format 3"
        }
    } catch { return "не удалось проверить ($($_.Exception.GetType().Name)): считается базой" }
    return $null
}
function Find-SqliteFiles($root, $label) {
    $found = @()
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { return $found }
    $errs = @()
    foreach ($f in Get-ChildItem -LiteralPath $root -Recurse -File -Force -ErrorAction SilentlyContinue -ErrorVariable errs) {
        $reason = Get-SqliteReason $f
        if ($reason) { $found += "  ${label}: $($f.FullName) — $reason" }
        if ($found.Count -ge 5) { return $found }
    }
    if ($errs.Count -gt 0) { $found += "  ${label}: $root — папку не удалось обойти: проверка не может ничего пропустить" }
    return $found
}
$sqliteProblems = @()
foreach ($s in $srcs) { $sqliteProblems += Find-SqliteFiles $s "источник" }
$sqliteProblems += Find-SqliteFiles $Dest "назначение"
if ($sqliteProblems.Count -gt 0) {
    throw ("Отказ: найдена база SQLite (или её служебные файлы). Перенос по файлам может испортить базу.`n" +
        (($sqliteProblems | Select-Object -First 10) -join "`n") +
        "`nБазу и резервы переносят только целым набором при закрытой программе или командами rt.py db-backup / db-restore. Ничего не изменено.")
}

# Ссылки и junction (за ними может быть чужая папка), рабочие копии Git и вложенность источника и назначения (T262-3).
function Find-UnsafeEntries($root, $label) {
    $found = @()
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { return $found }
    $link = [System.IO.FileAttributes]::ReparsePoint
    if ((Get-Item -LiteralPath $root -Force).Attributes -band $link) { return @("  ${label}: $root — сама папка — ссылка или junction") }
    $stack = New-Object System.Collections.Stack
    $stack.Push($root)
    while ($stack.Count -gt 0) {
        $dir = $stack.Pop()
        $errs = @()
        foreach ($e in Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue -ErrorVariable errs) {
            if ($e.Attributes -band $link) { $found += "  ${label}: $($e.FullName) — ссылка или junction" }
            elseif ($e.Name -ieq ".git") { $found += "  ${label}: $($e.FullName) — рабочая копия Git" }
            elseif ($e.PSIsContainer) { $stack.Push($e.FullName) }
            if ($found.Count -ge 5) { return $found }
        }
        if ($errs.Count -gt 0) { $found += "  ${label}: $dir — папку не удалось обойти: проверка не может ничего пропустить" }
    }
    return $found
}
# Настоящее расположение пути: junction и ссылки в родительских папках разрешаются (T274-4), иначе вложенность
# источника и назначения через ссылку не видна по тексту пути.
function Get-RealPath($path) {
    $p = [System.IO.Path]::GetFullPath($path).TrimEnd('\')
    for ($i = 0; $i -lt 32; $i++) {
        $changed = $false
        $cur = $p
        while ($cur) {
            # Атрибуты самой записи, без перехода по ссылке: так видна и ссылка с недоступной целью, которую
            # Test-Path считает несуществующей (T274b-4).
            $attrs = $null
            try { $attrs = [System.IO.File]::GetAttributes($cur) }
            catch [System.IO.FileNotFoundException], [System.IO.DirectoryNotFoundException] { $attrs = $null }
            catch { throw "Отказ: не удалось проверить путь $cur ($($_.Exception.Message)). Ничего не изменено." }
            if (($null -ne $attrs) -and ($attrs -band [System.IO.FileAttributes]::ReparsePoint)) {
                # Точка повторной обработки (junction, ссылка и др.) — только с читаемой и доступной целью;
                # иначе настоящее расположение неизвестно, и вложенность проверить нельзя.
                $item = Get-Item -LiteralPath $cur -Force -ErrorAction SilentlyContinue
                $t = if ($item -and $item.Target) { ([string]@($item.Target)[0]) -replace '^\\\?\?\\', '' } else { "" }
                if (-not $t) {
                    throw "Отказ: $cur — ссылка, junction или иная точка повторной обработки, куда она ведёт, прочитать не удалось. Ничего не изменено."
                }
                if (-not [System.IO.Path]::IsPathRooted($t)) { $t = Join-Path (Split-Path $cur -Parent) $t }
                if (-not (Test-Path -LiteralPath $t)) {
                    throw "Отказ: $cur — ссылка или junction на недоступный путь $t. Ничего не изменено."
                }
                $p = ([System.IO.Path]::GetFullPath($t)).TrimEnd('\') + $p.Substring($cur.Length)
                $changed = $true
                break
            }
            $parent = Split-Path $cur -Parent
            if (-not $parent -or $parent -eq $cur) { break }
            $cur = $parent
        }
        if (-not $changed) { return $p }
    }
    throw "Отказ: слишком много уровней ссылок в пути $path. Ничего не изменено."
}
$unsafeProblems = @()
$destPrefix = (Get-RealPath $Dest) + '\'
foreach ($s in $srcs) {
    $srcPrefix = (Get-RealPath $s) + '\'
    if ($srcPrefix.StartsWith($destPrefix, [System.StringComparison]::OrdinalIgnoreCase) -or
        $destPrefix.StartsWith($srcPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        $unsafeProblems += "  источник $s и назначение $Dest вложены друг в друга"
    }
    $unsafeProblems += Find-UnsafeEntries $s "источник"
}
$unsafeProblems += Find-UnsafeEntries $Dest "назначение"
if ($unsafeProblems.Count -gt 0) {
    throw ("Отказ: перенос небезопасен (ссылки/junction, рабочая копия Git или вложенные папки).`n" +
        (($unsafeProblems | Select-Object -First 10) -join "`n") +
        "`nПереносите обычные папки данных без ссылок и не помещайте источник в назначение (и наоборот). Ничего не изменено.")
}
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$log = @()
function Say($m) { Write-Host $m; $script:log += ("{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m) }
Say "назначение: $Dest"
foreach ($s in $srcs) {
    $files = Get-ChildItem $s -Recurse -File | Where-Object { $_.Name -notlike ".migrate.lock*" }
    Say "источник: $s ($($files.Count) файлов)"
    if ($DryRun) { continue }
    $copied = 0; $same = 0; $conf = 0
    foreach ($f in $files) {
        $rel = $f.FullName.Substring($s.Length).TrimStart('\')
        $d = Join-Path $Dest $rel
        New-Item -ItemType Directory -Force -Path (Split-Path $d) | Out-Null
        if (Test-Path $d) {
            if ((Get-FileHash $d).Hash -eq (Get-FileHash $f.FullName).Hash) { $same++; continue }
            $dItem = Get-Item $d
            $newerSrc = $f.LastWriteTime -gt $dItem.LastWriteTime
            $cdir = Join-Path $Dest "_conflicts\$stamp\$(Split-Path $rel)"
            New-Item -ItemType Directory -Force -Path $cdir | Out-Null
            if ($newerSrc) { Copy-Item $d (Join-Path $cdir ((Split-Path $rel -Leaf) + ".dest")) -Force; Copy-Item $f.FullName $d -Force }
            else { Copy-Item $f.FullName (Join-Path $cdir ((Split-Path $rel -Leaf) + ".src")) -Force }
            $conf++; Say "расхождение ${rel}: оставлен более новый, второй в _conflicts\$stamp"
            continue
        }
        $tmp = "$d.migrating"
        Copy-Item $f.FullName $tmp -Force
        if ((Get-FileHash $tmp).Hash -ne (Get-FileHash $f.FullName).Hash) { Remove-Item $tmp -Force; throw "Контрольная сумма не совпала: $($f.FullName). Источник не тронут." }
        Move-Item $tmp $d -Force
        $copied++
    }
    foreach ($f in $files) { $rel = $f.FullName.Substring($s.Length).TrimStart('\'); if (-not (Test-Path (Join-Path $Dest $rel))) { throw "В назначении не хватает $rel. Источник не тронут." } }
    Say "скопировано $copied, уже было $same, расхождений $conf"
    if (-not $KeepSource) {
        $new = "$s.moved-$stamp"
        try { Rename-Item $s (Split-Path $new -Leaf); Say "исходная папка переименована: $new" }
        catch { Say "переименовать не удалось ($($_.Exception.Message)) — оставлена как есть" }
    }
}
if ($DryRun) { Write-Host "Пробный прогон: ничего не изменено."; return }
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
Add-Content -Path (Join-Path $Dest "migration.log") -Value $log -Encoding UTF8
Write-Host "Готово. Запустите Claude Desktop и попросите проверить get_settings."
