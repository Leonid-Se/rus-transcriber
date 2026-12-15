# Синтетическая установка и обновление исключительно через -AcceptanceCopyOnly.
param([string]$Script, [switch]$CodePageRegressionOnly)
$ErrorActionPreference = "Stop"
$fixtureRoot = Split-Path $Script -Parent
$fixtureApp = if (Test-Path -LiteralPath (Join-Path $fixtureRoot "app\buildinfo.py")) {
    Join-Path $fixtureRoot "app"
} else { $fixtureRoot }
$base = Join-Path ([IO.Path]::GetTempPath()) ("layout-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$program = Join-Path $base "program"
$data = Join-Path $base "data"
New-Item -ItemType Directory -Path $base, $program, $data | Out-Null
[IO.File]::WriteAllText((Join-Path $base "rus-transcriber-acceptance.sandbox"), "synthetic")
$env:RUS_TRANSCRIBER_ACCEPTANCE_SANDBOX = "1"

function Require($condition, [string]$explanation) {
    if (-not $condition) { throw $explanation }
}
function Source([string]$name) {
    $root = Join-Path $base $name
    New-Item -ItemType Directory -Path $root | Out-Null
    foreach ($file in @("buildinfo.py", "storage.py", "install_database.py", "install_layout.py")) {
        Copy-Item -LiteralPath (Join-Path $fixtureApp $file) -Destination $root
    }
    foreach ($file in @("install-runtime.psm1", "runtime-versions.json", "requirements-lock-windows.txt", "models-lock.json")) {
        Copy-Item -LiteralPath (Join-Path $fixtureRoot $file) -Destination $root
    }
    Copy-Item -LiteralPath $Script -Destination (Join-Path $root "install.ps1")
    [IO.File]::WriteAllText((Join-Path $root "server.py"), 'VERSION = "2099.1.1.1"')
    return $root
}
function Install([string]$source, [string]$target = $program, [switch]$KeepStale) {
    $stdout = & (Join-Path $source "install.ps1") -Target $target -DataDir $data -SkipClaudeConfig -AcceptanceCopyOnly -KeepStaleFiles:$KeepStale
    return @{ code = $LASTEXITCODE; output = $stdout -join "`n" }
}

try {
    $v1 = Source "v1"
    $v2 = Source "v2"
    [IO.File]::WriteAllText((Join-Path $v1 "old_mod.py"), "# stale")
    [IO.File]::WriteAllText((Join-Path $v2 "new_mod.py"), "# new")
    $sentinel = Join-Path $data "user-sentinel.txt"
    [IO.File]::WriteAllText($sentinel, "preserve")
    $result = Install $v1
    Require ($result.code -eq 0) $result.output
    $app = Join-Path $program "app"
    Require ((Test-Path -LiteralPath (Join-Path $app "old_mod.py"))) "First app missing"
    $note = Join-Path $app "мой файл.txt"
    [IO.File]::WriteAllText($note, "preserved note")
    $result = Install $v2
    Require ($result.code -eq 0) $result.output
    Require (-not (Test-Path -LiteralPath (Join-Path $app "old_mod.py"))) "Stale module remains"
    Require (Test-Path -LiteralPath (Join-Path $app "new_mod.py")) "New module missing"
    Require ([IO.File]::ReadAllText($note) -eq "preserved note") "User note changed"
    Require ([IO.File]::ReadAllText($sentinel) -eq "preserve") "User data changed"
    "L update with BOM-capable output: stale files are removed"

    if (-not $CodePageRegressionOnly) {
        $unknown = Join-Path $base "unknown"
        New-Item -ItemType Directory -Path $unknown | Out-Null
        $unknownFile = Join-Path $unknown "server.py"
        [IO.File]::WriteAllText($unknownFile, "foreign application")
        $result = Install $v2 $unknown
        Require ($result.code -eq 1) "Unknown occupied target was accepted"
        Require ([IO.File]::ReadAllText($unknownFile) -eq "foreign application") "Unknown target changed"
        Require (-not (Test-Path -LiteralPath (Join-Path $unknown "app.new"))) "A stage was created in an unknown target"
        $localChange = Join-Path $app "new_mod.py"
        [IO.File]::WriteAllText($localChange, "# user edited")
        $result = Install $v2
        Require ($result.code -eq 1) "Changed delivered file was overwritten"
        Require ([IO.File]::ReadAllText($localChange) -eq "# user edited") "Changed delivered file was lost"
        Require (-not (Test-Path -LiteralPath (Join-Path $program "install-operation.json"))) "A refused update left a journal"

        # Устаревшие файлы во вложенных папках, правленый устаревший файл, смена только регистра имени
        function Put([string]$root, [string]$relative, [string]$text) {
            $path = Join-Path $root $relative
            New-Item -ItemType Directory -Path (Split-Path $path -Parent) -Force | Out-Null
            [IO.File]::WriteAllText($path, $text)
        }
        $v3 = Source "v3"
        foreach ($relative in @("tools/sub/nested_old.py", "tools/keep.py", "tools/Foo.py", "edited_old.py")) { Put $v3 $relative "# v3" }
        $v4 = Source "v4"
        foreach ($relative in @("tools/keep.py", "tools/foo.py")) { Put $v4 $relative "# v3" }
        Put $v4 "server.py" 'VERSION = "2099.1.1.4"'
        $result = Install $v3
        Require ($result.code -eq 0) $result.output
        Require ([IO.File]::ReadAllText($localChange) -eq "# user edited") "An edited file that left the delivery was not kept"
        [IO.File]::WriteAllText((Join-Path $app "edited_old.py"), "# edited by the user")
        $result = Install $v4
        Require ($result.code -eq 0) $result.output
        Require (-not (Test-Path -LiteralPath (Join-Path $app "tools/sub"))) "Nested stale file or its emptied folder remains"
        Require ([IO.File]::ReadAllText((Join-Path $app "edited_old.py")) -eq "# edited by the user") "Edited stale file was lost"
        Require (@(Get-ChildItem -LiteralPath (Join-Path $app "tools") -Name) -ccontains "foo.py") "Case-only rename was not applied"
        Require ([IO.File]::ReadAllText($note) -eq "preserved note") "User note changed after several updates"
        Require (-not (Test-Path -LiteralPath (Join-Path $program "app.old"))) "app.old remains after an update"
        "M nested stale files, edited stale file and case-only rename"

        # -KeepStaleFiles оставляет устаревшие файлы прежней поставки
        $v5 = Source "v5"
        Put $v5 "tools/foo.py" "# v3"
        Put $v5 "server.py" 'VERSION = "2099.1.1.5"'
        $result = Install $v5 -KeepStale
        Require ($result.code -eq 0) $result.output
        Require ([IO.File]::ReadAllText((Join-Path $app "tools/keep.py")) -eq "# v3") "-KeepStaleFiles removed a stale file"
        "N -KeepStaleFiles keeps stale files"

        # Ссылка внутри app: отказ до изменений, файл за ссылкой и сама ссылка не тронуты
        $outside = Join-Path $base "outside"
        Put $outside "victim.py" "# outside"
        $link = Join-Path $app "jn"
        New-Item -ItemType Junction -Path $link -Target $outside | Out-Null
        $v6 = Source "v6"
        Put $v6 "server.py" 'VERSION = "2099.1.1.6"'
        $result = Install $v6
        Require ($result.code -eq 1) "A link inside app was accepted"
        Require ([IO.File]::ReadAllText((Join-Path $outside "victim.py")) -eq "# outside") "File behind the link changed"
        Require ((Get-Item -LiteralPath $link -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) "The link itself changed"
        Require (-not (Test-Path -LiteralPath (Join-Path $program "app.new"))) "A stage was created next to a linked app"
        [IO.Directory]::Delete($link, $false)
        Require ([IO.File]::ReadAllText($sentinel) -eq "preserve") "User data changed"
        "O a link inside app is refused before any change"
    }
    "FAILED: 0"
    $resolved = (Resolve-Path -LiteralPath $base).Path
    if ($resolved -eq $base -and (Split-Path -Parent $resolved) -eq ([IO.Path]::GetTempPath()).TrimEnd("\") -and
        -not ((Get-Item -LiteralPath $resolved).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
} catch {
    $_ | Out-String
    "FAILED: 1"
    exit 1
}
