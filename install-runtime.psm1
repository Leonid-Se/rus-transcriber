# ---------- частный Python 3.13 и SQLite 3.54.1 (проверяется tests/install_runtime_harness.ps1) ----------
# Программа работает только на этом выпуске: NuGet-пакет python (Python Software Foundation) и sqlite3.dll с
# sqlite.org кладутся в <папка программы>\runtime; системный Python и его SQLite не используются. Смена выпуска —
# отдельный PR с новыми хэшами (таблица повторена в THIRD_PARTY_NOTICES.md, их сверяет tests/test_install_runtime.py).
# SHA3-256 архива SQLite в PowerShell 5.1 не посчитать — его считает скачанный Python (hashlib), см. Build-PrivateRuntime.
function Read-RuntimeSpec([string]$Path) {
    $data = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
    if (($data.schema -isnot [int] -and $data.schema -isnot [long]) -or $data.schema -ne 1 -or $data.provider -cne "nuget") {
        throw "Неподдерживаемый формат файла версий среды или поставщик: $Path"
    }
    $python = @($data.components | Where-Object { $_.name -ceq "python" })
    $sqlite = @($data.components | Where-Object { $_.name -ceq "sqlite" })
    if (@($data.components).Count -ne 2 -or $python.Count -ne 1 -or $sqlite.Count -ne 1) {
        throw "Файл версий должен содержать по одному компоненту Python и SQLite: $Path"
    }
    $spec = @{
        Provider = $data.provider
        PythonVersion = $python[0].version; PythonUrl = $python[0].url; PythonSha512 = $python[0].hashes.sha512
        SqliteVersion = $sqlite[0].version; SqliteUrl = $sqlite[0].url; SqliteZipSha256 = $sqlite[0].hashes.sha256
        SqliteZipSha3 = $sqlite[0].hashes.sha3_256; SqliteDllSha256 = $data.sqlite_dll.sha256
        SqliteDllPath = $data.sqlite_dll.path
    }
    if ($spec.PythonVersion -notmatch '^\d+\.\d+\.\d+$' -or
        $spec.SqliteVersion -notmatch '^\d+\.\d+\.\d+$' -or [version]$spec.SqliteVersion -lt [version]"3.51.3" -or
        $spec.PythonUrl -notmatch '^https://api\.nuget\.org/' -or $spec.SqliteUrl -notmatch '^https://sqlite\.org/' -or
        $spec.PythonSha512 -notmatch '^[a-f0-9]{128}$' -or $spec.SqliteZipSha256 -notmatch '^[a-f0-9]{64}$' -or
        $spec.SqliteZipSha3 -notmatch '^[a-f0-9]{64}$' -or $spec.SqliteDllSha256 -notmatch '^[a-f0-9]{64}$' -or
        $spec.SqliteDllPath -notmatch '^(?:[a-z0-9_-]+\\)+sqlite3\.dll$') {
        throw "В файле версий среды отсутствует обязательное закреплённое значение или оно некорректно: $Path"
    }
    return $spec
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
# Проверяем весь архив до записи. Папки создаём только для выбранных обычных файлов.
function Expand-ZipEntries([string]$Zip, [string]$Dest, [string]$Prefix = "") {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $root = [IO.Path]::GetFullPath($Dest).TrimEnd("\") + "\"
    $archive = [IO.Compression.ZipFile]::OpenRead($Zip)
    try {
        $targets = [Collections.Generic.Dictionary[string, object]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($entry in $archive.Entries) {
            $name = $entry.FullName.Replace('\', '/')
            $isDirectory = $name.EndsWith('/')
            $unixType = ($entry.ExternalAttributes -shr 16) -band 0xF000
            $dosAttributes = $entry.ExternalAttributes -band 0xFFFF
            if (($dosAttributes -band [IO.FileAttributes]::ReparsePoint) -or
                ($unixType -ne 0 -and $unixType -ne $(if ($isDirectory) { 0x4000 } else { 0x8000 })) -or
                ($isDirectory -and $entry.Length -ne 0) -or
                (-not $isDirectory -and ($dosAttributes -band [IO.FileAttributes]::Directory))) {
                throw "Запись архива не является обычным файлом или каталогом: $name"
            }
            $parts = $name.TrimEnd('/') -split '/'
            foreach ($part in $parts) {
                if (-not $part -or $part.EndsWith('.') -or $part.EndsWith(' ') -or
                    $part.IndexOfAny([IO.Path]::GetInvalidFileNameChars()) -ge 0 -or
                    $part -match '^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(\.|$)') {
                    throw "Небезопасное имя записи в архиве: $name"
                }
            }
            if ($isDirectory -or ($Prefix -and -not $name.StartsWith($Prefix, [StringComparison]::Ordinal))) { continue }
            $relative = $name.Substring($Prefix.Length)
            $target = [IO.Path]::GetFullPath((Join-Path $root ($relative -replace '/', '\')))
            if (-not $target.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
                throw "Запись архива выходит за папку назначения: $name"
            }
            if ($targets.ContainsKey($target)) { throw "Повтор записи в архиве: $name" }
            $targets.Add($target, $entry)
        }
        foreach ($target in $targets.Keys) {
            Assert-NoInstallLinks $target
            if (Test-Path -LiteralPath $target) { throw "Файл назначения уже существует: $target" }
            $parent = Split-Path $target -Parent
            while ($parent.Length -ge $root.Length) {
                if ($targets.ContainsKey($parent) -or (Test-Path -LiteralPath $parent -PathType Leaf)) {
                    throw "Файл находится на месте каталога назначения: $parent"
                }
                $parent = Split-Path $parent -Parent
            }
        }
        foreach ($target in $targets.Keys) {
            Assert-NoInstallLinks $target
            New-Item -ItemType Directory -Path (Split-Path $target -Parent) -Force -ErrorAction Stop | Out-Null
            [IO.Compression.ZipFileExtensions]::ExtractToFile($targets[$target], $target, $false)
        }
        return $targets.Count
    } finally { $archive.Dispose() }
}
# Что на самом деле видит Python из $PyExe: версия, разрядность, SQLite и совпадает ли путь загруженной sqlite3.dll с ожидаемым путём
# этого же Python (а не подхвачена чужая). Нет ответа — $null.
function Get-RuntimeFacts([string]$PyExe, [string]$DllRelativePath) {
    if (-not (Test-Path -LiteralPath $PyExe -PathType Leaf)) { return $null }
    $code = ("import sys,json,struct,os,sqlite3,ctypes; k=ctypes.windll.kernel32; k.GetModuleHandleW.restype=ctypes.c_void_p; " +
             "k.GetModuleFileNameW.argtypes=[ctypes.c_void_p,ctypes.c_wchar_p,ctypes.c_uint32]; h=k.GetModuleHandleW('sqlite3.dll'); " +
             "b=ctypes.create_unicode_buffer(1024); n=(k.GetModuleFileNameW(h,b,1024) if h else 0); " +
             "mine=os.path.normcase(os.path.realpath(os.path.join(sys.base_prefix,sys.argv[1]))); " +
             "print(json.dumps({'python':'%d.%d.%d'%sys.version_info[:3],'bits':struct.calcsize('P')*8,'sqlite':sqlite3.sqlite_version," +
             "'base':os.path.realpath(sys.base_prefix),'dll_ok':bool(n) and os.path.normcase(os.path.realpath(b.value))==mine}))")
    if ($DllRelativePath -notmatch '^(?:[a-z0-9_-]+\\)+sqlite3\.dll$') { return $null }
    $startInfo = New-Object Diagnostics.ProcessStartInfo
    $startInfo.FileName = $PyExe
    $startInfo.Arguments = '-I -B -S -c "' + $code + '" "' + $DllRelativePath + '"'
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $process = New-Object Diagnostics.Process
    $process.StartInfo = $startInfo
    try {
        if (-not $process.Start()) { return $null }
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(15000)) {
            $process.Kill()
            return $null
        }
        if ($process.ExitCode -ne 0 -or -not $stdout.Wait(1000) -or -not $stderr.Wait(1000)) { return $null }
        return $stdout.Result | ConvertFrom-Json -ErrorAction Stop
    } catch { return $null }
    finally { $process.Dispose() }
}
function Get-RuntimeIdentity($Spec) {
    return [ordered]@{
        schema = 1; provider = $Spec.Provider
        python = $Spec.PythonVersion; sqlite = $Spec.SqliteVersion
        python_package_sha512 = $Spec.PythonSha512; sqlite_zip_sha256 = $Spec.SqliteZipSha256
        sqlite_zip_sha3_256 = $Spec.SqliteZipSha3; sqlite_dll_sha256 = $Spec.SqliteDllSha256
        sqlite_dll_path = $Spec.SqliteDllPath; python_url = $Spec.PythonUrl; sqlite_url = $Spec.SqliteUrl
    }
}

function Read-VerifiedRuntimeIdentity([string]$RuntimeDir, $Spec) {
    $path = Join-Path $RuntimeDir "runtime-info.json"
    try {
        Assert-NoInstallLinks $path
        $info = Get-Content -LiteralPath $path -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ($info -isnot [pscustomobject] -or ($info.schema -isnot [int] -and $info.schema -isnot [long])) {
            return $null
        }
        $expected = Get-RuntimeIdentity $Spec
        foreach ($name in $expected.Keys) {
            $saved = $info.PSObject.Properties[$name]
            if ($null -eq $saved -or
                ($name -ne "schema" -and $saved.Value -isnot [string]) -or $saved.Value -cne $expected[$name]) {
                return $null
            }
        }
        return $info
    } catch { return $null }
}

function Save-RuntimeInstallReport([string]$RuntimeDir, $Spec, $Report) {
    $ErrorActionPreference = "Stop"
    $info = Read-VerifiedRuntimeIdentity $RuntimeDir $Spec
    if (-not $info) { throw "Паспорт среды не соответствует файлу версий: $RuntimeDir." }
    $path = Join-Path $RuntimeDir "runtime-info.json"
    $info | Add-Member -NotePropertyName last_install -NotePropertyValue $Report -Force
    $bytes = [Text.Encoding]::UTF8.GetBytes(($info | ConvertTo-Json -Depth 4) + [char]10)
    $tmp = "$path.$([Guid]::NewGuid().ToString('N')).tmp"
    $stream = [IO.File]::Open($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {
        try {
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        Assert-NoInstallLinks $path
        [IO.File]::Replace($tmp, $path, [NullString]::Value)
    } finally { [IO.File]::Delete($tmp) }
}

# $true — в $RuntimeDir стоит ровно закреплённый Python с закреплённой sqlite3.dll, и Python загружает именно её.
function Test-RuntimeOk([string]$RuntimeDir, $Spec, [string]$PyExe = (Join-Path $RuntimeDir "python.exe")) {
    if (-not (Read-VerifiedRuntimeIdentity $RuntimeDir $Spec)) { return $false }
    try {
        Assert-NoInstallLinks $PyExe
        Assert-NoInstallLinks (Join-Path $RuntimeDir $Spec.SqliteDllPath)
    } catch { return $false }
    $facts = Get-RuntimeFacts $PyExe $Spec.SqliteDllPath
    if (-not $facts) { return $false }
    return ($facts.base -ieq $RuntimeDir -and $facts.python -eq $Spec.PythonVersion -and [int]$facts.bits -eq 64 -and $facts.sqlite -eq $Spec.SqliteVersion -and
            [bool]$facts.dll_ok -and (Test-FileHash (Join-Path $RuntimeDir $Spec.SqliteDllPath) "SHA256" $Spec.SqliteDllSha256))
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
    if (Test-Path -LiteralPath $NewDir) { throw "Папка $NewDir уже есть, а записи начатой установки нет: её происхождение неизвестно, она оставлена на месте." }
    $nupkg = Join-Path $DownloadDir ("python." + $Spec.PythonVersion + ".nupkg")
    $sqlZip = Join-Path $DownloadDir ([IO.Path]::GetFileName(([Uri]$Spec.SqliteUrl).AbsolutePath))
    $sqlTmp = Join-Path $DownloadDir ("sqlite-" + $Spec.SqliteVersion + "-unpacked-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $NewDir -ErrorAction Stop | Out-Null
    try {
        Get-VerifiedFile $Spec.PythonUrl $nupkg "SHA512" $Spec.PythonSha512
        Get-VerifiedFile $Spec.SqliteUrl $sqlZip "SHA256" $Spec.SqliteZipSha256
        [void](Expand-ZipEntries $nupkg $NewDir "tools/")
        $py = Join-Path $NewDir "python.exe"
        $dll = Join-Path $NewDir $Spec.SqliteDllPath
        if (-not (Test-Path -LiteralPath $py) -or -not (Test-Path -LiteralPath $dll)) {
            throw "В пакете Python нет tools\python.exe или tools\$($Spec.SqliteDllPath)."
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
        $info = Get-RuntimeIdentity $Spec
        $info["built"] = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ss")
        $info["by"] = "install.ps1"
        $infoJson = ($info | ConvertTo-Json) + [char]10
        [IO.File]::WriteAllText((Join-Path $NewDir "runtime-info.json"), $infoJson, [Text.UTF8Encoding]::new($false))
        if (-not (Test-RuntimeOk $NewDir $Spec)) {
            throw "Собранный runtime не прошёл проверку: ожидались Python $($Spec.PythonVersion) и SQLite $($Spec.SqliteVersion) из $($Spec.SqliteDllPath)."
        }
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
    # метка копирования пакетов готовой среды (Copy-EnvironmentPackages): копирование не дошло до конца
    if (Test-Path -LiteralPath (Join-Path $VenvDir "rus-transcriber-copying")) { return "foreign" }
    if ($pyHome -notmatch '^(?:[a-z]:\\|\\\\)') { return "foreign" }
    try { $a = [IO.Path]::GetFullPath($pyHome).TrimEnd("\") } catch { return "foreign" }
    $b = [IO.Path]::GetFullPath($RuntimeDir).TrimEnd("\")
    # pip ставит последним шаг создания (ensurepip): без него среда недостроена
    if (($a -ieq $b) -and ($ver -eq $PythonVersion) -and
        (Test-Path -LiteralPath (Join-Path $VenvDir "Lib\site-packages\pip") -PathType Container)) { return "ok" }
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
    foreach ($relative in @("runtime\python.exe", (Join-Path "runtime" $Spec.SqliteDllPath), "runtime\runtime-info.json",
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

function Initialize-PrivateVenv([string]$VenvDir, [string]$RuntimePy, [string]$State, [switch]$WithoutPip) {
    if ($State -eq "missing") {
        if (Test-Path -LiteralPath $VenvDir) { throw "Папка $VenvDir появилась во время установки; она оставлена на месте." }
        $venvArgs = @("-I", "-B", "-m", "venv")
        if ($WithoutPip) { $venvArgs += "--without-pip" }
        & $RuntimePy @venvArgs $VenvDir | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "Не удалось создать .venv (код $LASTEXITCODE)." }
    }
}
# Готовая среда другой установки на этом компьютере, из которой можно взять пакеты вместо скачивания: тот же
# закреплённый Python с SQLite, .venv на нём и с pip, нет начатой установки (install-operation.json), нет ссылок.
# Кандидат только читается: проверка запускает его Python с -I -B -S, как проверку своей среды. Нет годного — $null.
function Find-EnvironmentDonor([string[]]$Candidates, [string]$Target, $Spec) {
    $own = [IO.Path]::GetFullPath($Target).TrimEnd("\")
    foreach ($candidate in $Candidates) {
        if (-not $candidate) { continue }
        try {
            $dir = [IO.Path]::GetFullPath($candidate).TrimEnd("\")
            if ($dir -ieq $own -or (Test-Path -LiteralPath (Join-Path $dir "install-operation.json"))) { continue }
            foreach ($relative in @(".venv\pyvenv.cfg", ".venv\Scripts\python.exe", ".venv\Lib\site-packages", "runtime\python.exe")) {
                Assert-NoInstallLinks (Join-Path $dir $relative)
            }
            $runtime = Join-Path $dir "runtime"
            if ((Get-VenvState (Join-Path $dir ".venv") $runtime $Spec.PythonVersion) -ne "ok") { continue }
            if (-not (Test-RuntimeOk $runtime $Spec (Join-Path $dir ".venv\Scripts\python.exe"))) { continue }
            return $dir
        } catch { continue }
    }
    return $null
}
# Копирует пакеты (Lib\site-packages) готовой среды $Donor в только что созданную без pip .venv. Пишет только в
# $VenvDir\Lib\site-packages и метку $VenvDir\rus-transcriber-copying, ничего не перезаписывает; ссылку
# (junction/symlink) в среде-источнике не обходит, а останавливается. Пока метка есть, .venv недостроена (Get-VenvState
# — foreign): при обрыве повтор чистой установки её убирает, а не берёт частично скопированные пакеты.
function Copy-EnvironmentPackages([string]$Donor, [string]$VenvDir) {
    $ErrorActionPreference = "Stop"
    $from = Join-Path $Donor ".venv\Lib\site-packages"
    $to = Join-Path $VenvDir "Lib\site-packages"
    Assert-NoInstallLinks $to
    if (@(Get-ChildItem -LiteralPath $to -Force).Count) { throw "Папка $to не пуста: пакеты готовой среды не копируются." }
    $marker = Join-Path $VenvDir "rus-transcriber-copying"
    [IO.File]::WriteAllText($marker, "")
    $pending = New-Object Collections.Generic.Stack[string]
    $pending.Push("")
    $count = 0
    while ($pending.Count) {
        $relative = $pending.Pop()
        $source = if ($relative) { Join-Path $from $relative } else { $from }
        if ([IO.File]::GetAttributes($source) -band [IO.FileAttributes]::ReparsePoint) {
            throw "$source — ссылка (junction/symlink): пакеты готовой среды не копируются."
        }
        [void][IO.Directory]::CreateDirectory($(if ($relative) { Join-Path $to $relative } else { $to }))
        foreach ($entry in [IO.Directory]::GetFileSystemEntries($source)) {
            $name = if ($relative) { Join-Path $relative ([IO.Path]::GetFileName($entry)) } else { [IO.Path]::GetFileName($entry) }
            $attributes = [IO.File]::GetAttributes($entry)
            if ($attributes -band [IO.FileAttributes]::Directory) { $pending.Push($name); continue }
            if ($attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$entry — ссылка: пакеты готовой среды не копируются." }
            [IO.File]::Copy($entry, (Join-Path $to $name), $false)
            $count++
        }
    }
    [IO.File]::Delete($marker)
    return $count
}
# Остатки прерванного запуска той же операции (вызывается только при открытой записи prepare-app/switch-app и под
# блокировкой). runtime.new строится только под такой записью — она своя; на чистой установке своя и .venv (папка
# программы была пуста до записи), недостроенная — убирается. Remove-DirNoFollow не заходит в ссылки.
function Remove-InterruptedEnvironment([string]$Program, [bool]$CleanInstall, $Spec) {
    $ErrorActionPreference = "Stop"
    $staged = Join-Path $Program "runtime.new"
    $venv = Join-Path $Program ".venv"
    Assert-NoInstallLinks $staged
    Assert-NoInstallLinks $venv
    Remove-DirNoFollow $staged
    if ($CleanInstall -and (Get-VenvState $venv (Join-Path $Program "runtime") $Spec.PythonVersion) -eq "foreign") {
        Remove-DirNoFollow $venv
    }
}

function Get-ReservedRuntimePath([string]$Program, [string]$Name) {
    if ($Name -cnotmatch '^environment\.previous-[a-f0-9]{32}$') {
        throw "Некорректное имя резерва частной среды."
    }
    $folder = Join-Path $Program $Name
    Assert-NoInstallLinks $folder
    return $folder
}

function Save-PreviousRuntimePair([string]$Program, [string]$Name) {
    $ErrorActionPreference = "Stop"
    $folder = Get-ReservedRuntimePath $Program $Name
    foreach ($relative in @(".venv", "runtime", "environment-files.json")) {
        Assert-NoInstallLinks (Join-Path $Program $relative)
    }
    if (Test-Path -LiteralPath $folder) { throw "Резерв среды уже существует: $folder." }
    [void](New-Item -ItemType Directory -Path $folder)
    try {
        foreach ($relative in @(".venv", "runtime")) {
            [IO.Directory]::Move((Join-Path $Program $relative), (Join-Path $folder $relative))
        }
        $inventory = Join-Path $Program "environment-files.json"
        if (Test-Path -LiteralPath $inventory -PathType Leaf) {
            [IO.File]::Move($inventory, (Join-Path $folder "environment-files.json"))
        }
    } catch {
        Restore-PreviousRuntimePair $Program $Name
        throw
    }
}

function Restore-PreviousRuntimePair([string]$Program, [string]$Name) {
    $ErrorActionPreference = "Stop"
    $folder = Get-ReservedRuntimePath $Program $Name
    if (-not (Test-Path -LiteralPath $folder -PathType Container)) { return }
    $failed = Join-Path $Program ("environment.interrupted-" + [Guid]::NewGuid().ToString("N"))
    foreach ($relative in @("runtime", ".venv", "environment-files.json")) {
        $reserved = Join-Path $folder $relative
        $live = Join-Path $Program $relative
        Assert-NoInstallLinks $reserved
        Assert-NoInstallLinks $live
        if (-not (Test-Path -LiteralPath $reserved)) { continue }
        if (Test-Path -LiteralPath $live) {
            if (-not (Test-Path -LiteralPath $failed)) { [void](New-Item -ItemType Directory -Path $failed) }
            Move-Item -LiteralPath $live -Destination (Join-Path $failed $relative) -ErrorAction Stop
        }
        Move-Item -LiteralPath $reserved -Destination $live -ErrorAction Stop
    }
    if (-not @(Get-ChildItem -LiteralPath $folder -Force).Count) { [IO.Directory]::Delete($folder, $false) }
}

# Закреплённый набор пакетов (requirements-lock-windows.txt): «имя==версия --hash=sha256:<64 hex>» на строку,
# комментарии и пустые строки пропускаются, раздел после «# --- sdist-only» — строки без wheel на индексе.
# Возвращает Versions (имя -> версия, имя нормализовано: нижний регистр, '_' -> '-'), Lines (имя -> строка lock),
# WheelLines и SdistLines. Любая строка вне формата, повтор имени или пустой файл — отказ исключением.
function Read-PackageLock([string]$Path) {
    Assert-NoInstallLinks $Path
    $versions = @{}; $lines = @{}; $wheelLines = @(); $sdistLines = @()
    $section = "wheel"
    foreach ($raw in @(Get-Content -LiteralPath $Path -Encoding UTF8)) {
        $line = ([string]$raw).Trim()
        if (-not $line) { continue }
        if ($line.StartsWith("# --- sdist-only")) { $section = "sdist"; continue }
        if ($line.StartsWith("#")) { continue }
        if ($line -notmatch '^([A-Za-z0-9_.-]+)==(\S+) --hash=sha256:([0-9a-f]{64})$') {
            throw "Строка lock не по формату 'имя==версия --hash=sha256:<64 hex>': $line"
        }
        $name = $Matches[1].ToLower().Replace("_", "-")
        if ($versions.ContainsKey($name)) { throw "Пакет $name повторяется в lock: $Path" }
        $versions[$name] = $Matches[2]
        $lines[$name] = $line
        if ($section -eq "sdist") { $sdistLines += $line } else { $wheelLines += $line }
    }
    if (-not $versions.Count) { throw "Lock пуст: $Path" }
    return [pscustomobject]@{ Versions = $versions; Lines = $lines; WheelLines = $wheelLines; SdistLines = $sdistLines }
}
# Сверка состава среды с lock: $null — совпало; иначе строка причин. Ожидаемое должно стоять ровно, лишнее
# у среды не допускается, кроме $AllowedExtra (gigaam — проверяется отдельно по манифесту моделей).
function Test-LockComposition($Expected, $Actual, [string[]]$AllowedExtra = @()) {
    $problems = @()
    foreach ($name in $Expected.Keys) {
        $want = [string]$Expected[$name]
        $got = if ($Actual.ContainsKey($name)) { [string]$Actual[$name] } else { "" }
        if ($got -cne $want) { $problems += "$name (в lock $want, в среде '$got')" }
    }
    foreach ($name in $Actual.Keys) {
        $got = [string]$Actual[$name]
        if ($got -and -not $Expected.ContainsKey($name) -and $AllowedExtra -cnotcontains $name) {
            $problems += "$name=$got (есть в среде, нет в lock)"
        }
    }
    if ($problems.Count) { return ($problems -join "; ") }
    return $null
}

Export-ModuleMember -Function Read-RuntimeSpec, Get-InstallEnvironment, Initialize-PrivateRuntime,
    Initialize-PrivateVenv, Find-EnvironmentDonor, Copy-EnvironmentPackages, Save-RuntimeInstallReport, Get-VenvState, Get-RuntimeFacts, Test-RuntimeOk, Assert-NoInstallLinks,
    Save-PreviousRuntimePair, Restore-PreviousRuntimePair, Remove-InterruptedEnvironment, Read-PackageLock, Test-LockComposition
