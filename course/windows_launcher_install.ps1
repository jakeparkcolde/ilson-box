# Pure ASCII, Windows PowerShell 5.1 and PS 7 compatible.
# Installs the Windows course desktop/Start Menu launcher into a real or isolated folder.

function Get-IlsonLauncherUnicodeText([int[]]$Codes) {
    $sb = New-Object Text.StringBuilder
    foreach ($code in $Codes) { $null = $sb.Append([char]$code) }
    return $sb.ToString()
}

function Get-IlsonLauncherSha256([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try {
            $hash = $sha.ComputeHash($stream)
            return ([BitConverter]::ToString($hash).Replace('-', '').ToLowerInvariant())
        } finally { $stream.Dispose() }
    } finally { $sha.Dispose() }
}

function Test-IlsonLauncherReparse([string]$Path, [bool]$AllowCloudDir = $false) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) { return $false }
    if ($AllowCloudDir -and $item.PSIsContainer) {
        $lt = $null
        try { $lt = $item.LinkType } catch { $lt = $null }
        if ($lt -in @('SymbolicLink', 'Junction')) { return $true }
        if ($env:OS -ne 'Windows_NT' -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $true }
        return $false
    }
    return [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint)
}

function Test-IlsonLauncherTreeSafe([string]$Path, [bool]$AllowPosixSystemLinks = $false) {
    $current = [IO.Path]::GetFullPath($Path)
    while ($current) {
        if ($AllowPosixSystemLinks -and ($current -in @('/var', '/tmp', '/etc'))) {
            $parent = [IO.Path]::GetDirectoryName($current)
            if ($parent -eq $current) { break }; $current = $parent; continue
        }
        if (Test-IlsonLauncherReparse $current $false) { return $false }
        $parent = [IO.Path]::GetDirectoryName($current)
        if ($parent -eq $current) { break }
        $current = $parent
    }
    return $true
}

function Format-IlsonShortcutArg([string]$Value) {
    if ([string]::IsNullOrEmpty($Value)) { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $sb = New-Object Text.StringBuilder
    $null = $sb.Append('"')
    $slashes = 0
    foreach ($ch in $Value.ToCharArray()) {
        if ($ch -eq '\') {
            $slashes++
        } elseif ($ch -eq '"') {
            $null = $sb.Append('\', $slashes * 2 + 1)
            $null = $sb.Append('"')
            $slashes = 0
        } else {
            if ($slashes -gt 0) { $null = $sb.Append('\', $slashes); $slashes = 0 }
            $null = $sb.Append($ch)
        }
    }
    if ($slashes -gt 0) { $null = $sb.Append('\', $slashes * 2) }
    $null = $sb.Append('"')
    return $sb.ToString()
}

function Format-IlsonShortcutArgs([string[]]$ArgList) {
    $parts = @()
    foreach ($arg in $ArgList) { $parts += (Format-IlsonShortcutArg $arg) }
    return ($parts -join ' ')
}

function Resolve-IlsonLauncherPythonTarget([string]$PythonPath) {
    $dir = [IO.Path]::GetDirectoryName($PythonPath)
    if ($dir) {
        $pythonw = Join-Path $dir 'pythonw.exe'
        if ((Test-Path -LiteralPath $pythonw -PathType Leaf) -and -not (Test-IlsonLauncherReparse $pythonw $false)) {
            return [pscustomobject]@{ TargetPath = $pythonw; WindowStyle = 1 }
        }
    }
    return [pscustomobject]@{ TargetPath = $PythonPath; WindowStyle = 7 }
}

function Read-IlsonManagedJson([string]$Path, [bool]$AllowPosixLinks = $false) {
    $map = @{}
    if (-not (Test-IlsonLauncherTreeSafe $Path $AllowPosixLinks)) {
        return [pscustomobject]@{ Status = 'PreservedSymlink'; Entries = $map }
    }
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) {
        return [pscustomobject]@{ Status = 'Missing'; Entries = $map }
    }
    if (Test-IlsonLauncherReparse $Path $false) {
        return [pscustomobject]@{ Status = 'PreservedSymlink'; Entries = $map }
    }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return [pscustomobject]@{ Status = 'PreservedExisting'; Entries = $map }
    }
    $raw = $null
    try {
        $utf8 = New-Object Text.UTF8Encoding($false)
        $raw = [IO.File]::ReadAllText($Path, $utf8)
    } catch {
        return [pscustomobject]@{ Status = 'PreservedCorrupt'; Entries = $map }
    }
    if ([string]::IsNullOrWhiteSpace($raw)) {
        return [pscustomobject]@{ Status = 'PreservedCorrupt'; Entries = $map }
    }
    $obj = $null
    try {
        $obj = ($raw | ConvertFrom-Json)
    } catch {
        return [pscustomobject]@{ Status = 'PreservedCorrupt'; Entries = $map }
    }
    if ($null -eq $obj -or -not ($obj -is [PSCustomObject])) {
        return [pscustomobject]@{ Status = 'PreservedForeign'; Entries = $map }
    }
    $topNames = @($obj.PSObject.Properties | ForEach-Object { $_.Name })
    if (($topNames -notcontains 'schema') -or ($topNames -notcontains 'entries')) {
        return [pscustomobject]@{ Status = 'PreservedForeign'; Entries = $map }
    }
    foreach ($n in $topNames) {
        if ($n -notin @('schema', 'entries')) {
            return [pscustomobject]@{ Status = 'PreservedForeign'; Entries = $map }
        }
    }
    if ($obj.schema -ne 1 -or $null -eq $obj.entries -or -not ($obj.entries -is [PSCustomObject])) {
        return [pscustomobject]@{ Status = 'PreservedForeign'; Entries = $map }
    }
    foreach ($prop in $obj.entries.PSObject.Properties) {
        $val = $prop.Value
        if ($null -eq $val -or -not ($val -is [PSCustomObject])) {
            return [pscustomobject]@{ Status = 'PreservedForeign'; Entries = $map }
        }
        $valNames = @($val.PSObject.Properties | ForEach-Object { $_.Name })
        if (($valNames -notcontains 'sha256') -or -not ($val.sha256 -is [string]) -or [string]::IsNullOrWhiteSpace($val.sha256)) {
            return [pscustomobject]@{ Status = 'PreservedForeign'; Entries = $map }
        }
        $map[$prop.Name] = $val
    }
    return [pscustomobject]@{ Status = 'Valid'; Entries = $map }
}

function Save-IlsonManagedJson([string]$Path, [hashtable]$Entries) {
    $utf8 = New-Object Text.UTF8Encoding($false)
    $ordered = [ordered]@{}
    foreach ($k in @($Entries.Keys | Sort-Object)) { $ordered[$k] = $Entries[$k] }
    $payload = [ordered]@{ schema = 1; entries = $ordered }
    $json = ($payload | ConvertTo-Json -Depth 5) + "`n"
    [IO.File]::WriteAllText($Path, $json, $utf8)
}

function Test-IlsonManagedFilePlan([string]$Path, [byte[]]$Bytes, [hashtable]$Managed, [string]$Key, [bool]$AllowPosixLinks) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $wantHash = ([BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '').ToLowerInvariant()) } finally { $sha.Dispose() }
    if (-not (Test-IlsonLauncherTreeSafe $Path $AllowPosixLinks)) {
        return [pscustomobject]@{ Action = 'PreservedUnsafePath'; WantHash = $wantHash }
    }
    $existing = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        if (Test-IlsonLauncherReparse $Path $false) {
            return [pscustomobject]@{ Action = 'PreservedUnsafePath'; WantHash = $wantHash }
        }
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
            return [pscustomobject]@{ Action = 'PreservedExisting'; WantHash = $wantHash }
        }
        $curHash = Get-IlsonLauncherSha256 $Path
        if ($curHash -eq $wantHash) {
            return [pscustomobject]@{ Action = 'UpToDate'; WantHash = $wantHash }
        }
        $prev = if ($Managed.ContainsKey($Key)) { $Managed[$Key].sha256 } else { $null }
        if ($prev -and $prev -eq $curHash) {
            return [pscustomobject]@{ Action = 'Update'; WantHash = $wantHash }
        }
        return [pscustomobject]@{ Action = 'PreservedUserModified'; WantHash = $wantHash }
    }
    return [pscustomobject]@{ Action = 'Create'; WantHash = $wantHash }
}

function Write-IlsonManagedFile([string]$Path, [byte[]]$Bytes, [hashtable]$Managed, [string]$Key, [bool]$AllowPosixLinks) {
    $plan = Test-IlsonManagedFilePlan $Path $Bytes $Managed $Key $AllowPosixLinks
    if ($plan.Action -like 'Preserved*') { return $plan.Action }
    if ($plan.Action -eq 'UpToDate') {
        $Managed[$Key] = [ordered]@{ sha256 = $plan.WantHash }
        return 'UpToDate'
    }
    if ($plan.Action -eq 'Update') {
        [IO.File]::WriteAllBytes($Path, $Bytes)
        $Managed[$Key] = [ordered]@{ sha256 = $plan.WantHash }
        return 'Updated'
    }
    $stream = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try { $stream.Write($Bytes, 0, $Bytes.Length) } finally { $stream.Dispose() }
    $Managed[$Key] = [ordered]@{ sha256 = $plan.WantHash }
    return 'Created'
}

function Write-IlsonManagedShortcut {
    param(
        [string]$SlotKey,
        [string]$LnkPath,
        [string]$TargetPath,
        [string]$Arguments,
        [string]$WorkingDirectory,
        [string]$Description,
        [int]$WindowStyle,
        [string]$IconLocation,
        [hashtable]$Managed,
        [scriptblock]$ShortcutWriter
    )
    $existingLnk = Get-Item -LiteralPath $LnkPath -Force -ErrorAction SilentlyContinue
    if ($null -ne $existingLnk) {
        if (Test-IlsonLauncherReparse $LnkPath $false) { return [pscustomobject]@{ Status = 'PreservedSymlink'; Path = $LnkPath } }
        if (-not (Test-Path -LiteralPath $LnkPath -PathType Leaf)) { return [pscustomobject]@{ Status = 'PreservedExisting'; Path = $LnkPath } }
        $curHash = Get-IlsonLauncherSha256 $LnkPath
        $rec = if ($Managed.ContainsKey($SlotKey)) { $Managed[$SlotKey] } else { $null }
        if ($rec -and $rec.sha256 -eq $curHash) {
            $sameSpec = ($rec.target -eq $TargetPath -and $rec.arguments -eq $Arguments -and $rec.working_dir -eq $WorkingDirectory -and $rec.icon -eq $IconLocation -and [int]$rec.window_style -eq $WindowStyle)
            if ($sameSpec) {
                return [pscustomobject]@{ Status = 'UpToDate'; Path = $LnkPath }
            }
            $spec = [pscustomobject]@{ Path = $LnkPath; TargetPath = $TargetPath; Arguments = $Arguments; WorkingDirectory = $WorkingDirectory; Description = $Description; WindowStyle = $WindowStyle; IconLocation = $IconLocation }
            & $ShortcutWriter $spec
            $newHash = Get-IlsonLauncherSha256 $LnkPath
            $Managed[$SlotKey] = [ordered]@{ path = $LnkPath; sha256 = $newHash; target = $TargetPath; arguments = $Arguments; working_dir = $WorkingDirectory; icon = $IconLocation; window_style = $WindowStyle }
            return [pscustomobject]@{ Status = 'Updated'; Path = $LnkPath }
        }
        return [pscustomobject]@{ Status = 'PreservedUserModified'; Path = $LnkPath }
    }
    $spec = [pscustomobject]@{ Path = $LnkPath; TargetPath = $TargetPath; Arguments = $Arguments; WorkingDirectory = $WorkingDirectory; Description = $Description; WindowStyle = $WindowStyle; IconLocation = $IconLocation }
    & $ShortcutWriter $spec
    if (-not (Test-Path -LiteralPath $LnkPath -PathType Leaf)) { throw 'SHORTCUT_NOT_CREATED' }
    $createdHash = Get-IlsonLauncherSha256 $LnkPath
    $Managed[$SlotKey] = [ordered]@{ path = $LnkPath; sha256 = $createdHash; target = $TargetPath; arguments = $Arguments; working_dir = $WorkingDirectory; icon = $IconLocation; window_style = $WindowStyle }
    return [pscustomobject]@{ Status = 'Created'; Path = $LnkPath }
}

function Install-IlsonWindowsLauncher {
    param(
        [string]$InstallRoot = '',
        [string]$PythonPath = '',
        [string]$DesktopDir = '',
        [string]$StartMenuProgramsDir = '',
        [switch]$DryRun,
        [switch]$AllowNonWindowsMock,
        [scriptblock]$ShortcutWriter = $null
    )
    $appName = Get-IlsonLauncherUnicodeText @(0xC77C, 0xC190)
    $settingsName = $appName + ' ' + (Get-IlsonLauncherUnicodeText @(0xC124, 0xC815))
    $descOpen = $appName + ' ' + (Get-IlsonLauncherUnicodeText @(0xC5C5, 0xBB34, 0x0020, 0xD654, 0xBA74, 0x0020, 0xC5F4, 0xAE30))
    $descSettings = $appName + ' ' + (Get-IlsonLauncherUnicodeText @(0xC124, 0xC815, 0x0020, 0xBC0F, 0x0020, 0xC9C4, 0xB2E8))

    if (-not $InstallRoot) {
        $InstallRoot = Join-Path $env:LOCALAPPDATA 'ilson-course'
    }
    if ($DryRun) {
        $msgPlanned = Get-IlsonLauncherUnicodeText @(0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xC77C,0xC190,0x0020,0xC544,0xC774,0xCF58,0x0020,0xBC0F,0x0020,0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC77C,0xC190,0x0020,0xC124,0xC815,0x0020,0xC0DD,0xC131,0x0020,0xC608,0xC815,0x0028,0xBAA8,0xC758,0x0020,0xC2E4,0xD589,0x0029)
        return [pscustomobject]@{
            Status = 'Planned'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = @{}
            Shortcuts = @{}
            Warnings = @()
            Message = $msgPlanned
        }
    }
    if ($env:OS -ne 'Windows_NT' -and -not $AllowNonWindowsMock) {
        $warnNonWin = Get-IlsonLauncherUnicodeText @(0x0057,0x0069,0x006E,0x0064,0x006F,0x0077,0x0073,0xAC00,0x0020,0xC544,0xB2CC,0x0020,0xD658,0xACBD,0xC774,0xB77C,0x0020,0xBC14,0xD0D5,0xD654,0xBA74,0xACFC,0x0020,0xC2DC,0xC791,0x0020,0xBA54,0xB274,0xB97C,0x0020,0xBCC0,0xACBD,0xD558,0xC9C0,0x0020,0xC54A,0xC558,0xC2B5,0xB2C8,0xB2E4,0x002E)
        $msgNonWin = Get-IlsonLauncherUnicodeText @(0x0057,0x0069,0x006E,0x0064,0x006F,0x0077,0x0073,0xAC00,0x0020,0xC544,0xB2CC,0x0020,0xD658,0xACBD,0xC774,0xB77C,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xC0DD,0xC131,0xC744,0x0020,0xAC74,0xB108,0xB6F0,0xC5C8,0xC2B5,0xB2C8,0xB2E4,0x002E)
        return [pscustomobject]@{
            Status = 'SkippedNonWindows'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = @{}
            Shortcuts = @{}
            Warnings = @($warnNonWin)
            Message = $msgNonWin
        }
    }

    $allowPosixLinks = ($env:OS -ne 'Windows_NT' -and $AllowNonWindowsMock)
    $warnings = New-Object Collections.ArrayList
    $fileResults = [ordered]@{}
    $shortcutResults = [ordered]@{}

    if (-not $PythonPath) {
        $pathFile = Join-Path $InstallRoot 'python-path.txt'
        if ((Test-Path -LiteralPath $pathFile -PathType Leaf) -and -not (Test-IlsonLauncherReparse $pathFile $false)) {
            $PythonPath = [IO.File]::ReadAllText($pathFile, [Text.Encoding]::UTF8).Trim()
        }
    }
    if (-not $PythonPath -or -not (Test-Path -LiteralPath $PythonPath -PathType Leaf) -or (Test-IlsonLauncherReparse $PythonPath $false)) {
        $msgPyMissing = Get-IlsonLauncherUnicodeText @(0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xC0DD,0xC131,0xC744,0x0020,0xAC74,0xB108,0xB6F0,0xC5C8,0xC2B5,0xB2C8,0xB2E4,0x0028,0xC124,0xCE58,0xB41C,0x0020,0x0050,0x0079,0x0074,0x0068,0x006F,0x006E,0x0020,0xD655,0xC778,0x0020,0xD544,0xC694,0x0029,0x002E,0x0020,0xAE30,0xC874,0x0020,0xC124,0xCE58,0xB294,0x0020,0xC815,0xC0C1,0xC785,0xB2C8,0xB2E4,0x002E)
        $warnPyMissing = Get-IlsonLauncherUnicodeText @(0xC124,0xCE58,0xB41C,0x0020,0x0050,0x0079,0x0074,0x0068,0x006F,0x006E,0x0020,0xC2E4,0xD589,0x0020,0xD30C,0xC77C,0xC744,0x0020,0xCC3E,0xC9C0,0x0020,0xBABB,0xD588,0xAC70,0xB098,0x0020,0xACBD,0xB85C,0xAC00,0x0020,0xC548,0xC804,0xD558,0xC9C0,0x0020,0xC54A,0xC2B5,0xB2C8,0xB2E4,0x002E,0x0020,0xC124,0xCE58,0xAE30,0xB97C,0x0020,0xB2E4,0xC2DC,0x0020,0xC2E4,0xD589,0xD574,0x0020,0xC8FC,0xC138,0xC694,0x002E)
        return [pscustomobject]@{
            Status = 'Failed'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @($warnPyMissing)
            Message = $msgPyMissing
        }
    }

    # Resolve embedded launcher payloads or standalone sibling files.
    $pyBytes = $null; $uiBytes = $null; $icoBytes = $null
    if ($script:CourseLauncherPy) {
        $pyBytes = [Convert]::FromBase64String($script:CourseLauncherPy)
    } elseif ($PSScriptRoot -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'windows_launcher.py') -PathType Leaf)) {
        $pyBytes = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'windows_launcher.py'))
    }
    if ($script:CourseLauncherUiPs1) {
        $uiBytes = [Convert]::FromBase64String($script:CourseLauncherUiPs1)
    } elseif ($PSScriptRoot -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'windows_launcher_ui.ps1') -PathType Leaf)) {
        $uiBytes = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'windows_launcher_ui.ps1'))
    }
    if ($script:CourseLauncherIco) {
        $icoBytes = [Convert]::FromBase64String($script:CourseLauncherIco)
    } elseif ($PSScriptRoot -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'windows_launcher.ico') -PathType Leaf)) {
        $icoBytes = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'windows_launcher.ico'))
    }
    if (-not $pyBytes -or -not $uiBytes) {
        $warnPayload = Get-IlsonLauncherUnicodeText @(0xB7F0,0xCC98,0x0020,0xC124,0xCE58,0x0020,0xB370,0xC774,0xD130,0xB97C,0x0020,0xCC3E,0xC9C0,0x0020,0xBABB,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E)
        $msgPayload = Get-IlsonLauncherUnicodeText @(0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xC900,0xBE44,0xB97C,0x0020,0xAC74,0xB108,0xB6F0,0xC5C8,0xC2B5,0xB2C8,0xB2E4,0x0028,0xB7F0,0xCC98,0x0020,0xD30C,0xC77C,0x0020,0xB204,0xB77D,0x0029,0x002E,0x0020,0xAE30,0xC874,0x0020,0xC124,0xCE58,0xB294,0x0020,0xC815,0xC0C1,0xC774,0xBA70,0x0020,0xC124,0xCE58,0xAE30,0xB97C,0x0020,0xB2E4,0xC2DC,0x0020,0xC2E4,0xD589,0xD574,0x0020,0xC8FC,0xC138,0xC694,0x002E)
        return [pscustomobject]@{
            Status = 'Failed'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @($warnPayload)
            Message = $msgPayload
        }
    }

    $launcherDir = Join-Path $InstallRoot 'launcher'
    if (-not (Test-IlsonLauncherTreeSafe $launcherDir $allowPosixLinks)) {
        $warnUnsafeDir = Get-IlsonLauncherUnicodeText @(0xB7F0,0xCC98,0x0020,0xD3F4,0xB354,0x0020,0xACBD,0xB85C,0xC5D0,0x0020,0xC2EC,0xB9C1,0xD06C,0x0020,0xB4F1,0x0020,0xC5F0,0xACB0,0x0020,0xACBD,0xB85C,0xAC00,0x0020,0xC788,0xC5B4,0x0020,0xBCC0,0xACBD,0xD558,0xC9C0,0x0020,0xC54A,0xACE0,0x0020,0xBCF4,0xC874,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E)
        $msgUnsafeDir = Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xACBD,0xB85C,0xB97C,0x0020,0xBCF4,0xC874,0xD558,0xAE30,0x0020,0xC704,0xD574,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xB9CC,0xB4E4,0xC9C0,0x0020,0xC54A,0xC558,0xC2B5,0xB2C8,0xB2E4,0x0028,0xB7F0,0xCC98,0x0020,0xD3F4,0xB354,0x0020,0xACBD,0xB85C,0xAC00,0x0020,0xC5F0,0xACB0,0x0020,0xACBD,0xB85C,0xC784,0x0029,0x002E,0x0020,0xAE30,0xC874,0x0020,0xC124,0xCE58,0xB294,0x0020,0xC815,0xC0C1,0xC785,0xB2C8,0xB2E4,0x002E)
        return [pscustomobject]@{
            Status = 'Preserved'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @($warnUnsafeDir)
            Message = $msgUnsafeDir
        }
    }
    $existingLauncherDir = Get-Item -LiteralPath $launcherDir -Force -ErrorAction SilentlyContinue
    if (($null -ne $existingLauncherDir) -and -not (Test-Path -LiteralPath $launcherDir -PathType Container)) {
        $warnDirConflict = Get-IlsonLauncherUnicodeText @(0xB7F0,0xCC98,0x0020,0xD3F4,0xB354,0x0020,0xC704,0xCE58,0xC5D0,0x0020,0xAE30,0xC874,0x0020,0xD30C,0xC77C,0xC774,0x0020,0xC788,0xC5B4,0x0020,0xBCC0,0xACBD,0xD558,0xC9C0,0x0020,0xC54A,0xACE0,0x0020,0xBCF4,0xC874,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E)
        $msgDirConflict = Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xD30C,0xC77C,0xC744,0x0020,0xBCF4,0xC874,0xD558,0xAE30,0x0020,0xC704,0xD574,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xB9CC,0xB4E4,0xC9C0,0x0020,0xC54A,0xC558,0xC2B5,0xB2C8,0xB2E4,0x0028,0xB7F0,0xCC98,0x0020,0xD3F4,0xB354,0x0020,0xC774,0xB984,0xACFC,0x0020,0xAC19,0xC740,0x0020,0xD30C,0xC77C,0xC774,0x0020,0xC788,0xC74C,0x0029,0x002E,0x0020,0xAE30,0xC874,0x0020,0xC124,0xCE58,0xB294,0x0020,0xC815,0xC0C1,0xC785,0xB2C8,0xB2E4,0x002E)
        return [pscustomobject]@{
            Status = 'Preserved'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @($warnDirConflict)
            Message = $msgDirConflict
        }
    }

    $managedFilesPath = Join-Path $launcherDir 'managed-launcher.json'
    $managedShortcutsPath = Join-Path $launcherDir 'managed-shortcuts.json'
    $managedFilesRes = Read-IlsonManagedJson $managedFilesPath $allowPosixLinks
    $managedShortcutsRes = Read-IlsonManagedJson $managedShortcutsPath $allowPosixLinks
    $jsonConflicts = @()
    if ($managedFilesRes.Status -like 'Preserved*') {
        $fileResults['managed-launcher.json'] = $managedFilesRes.Status
        $jsonConflicts += 'managed-launcher.json'
    }
    if ($managedShortcutsRes.Status -like 'Preserved*') {
        $fileResults['managed-shortcuts.json'] = $managedShortcutsRes.Status
        $jsonConflicts += 'managed-shortcuts.json'
    }
    if ($jsonConflicts.Count -gt 0) {
        $jNames = ($jsonConflicts -join ', ')
        $warnJson = (Get-IlsonLauncherUnicodeText @(0xAD00,0xB9AC,0x0020,0xD30C,0xC77C,0x0020,0xBCF4,0xC874,0xB428,0x0028,0xC218,0xB3D9,0x0020,0xD655,0xC778,0x0020,0xD544,0xC694,0x0029,0x003A,0x0020)) + $jNames
        $msgJson = (Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xAD00,0xB9AC,0x0020,0xD30C,0xC77C,0x0028)) + $jNames + (Get-IlsonLauncherUnicodeText @(0x0029,0xC774,0x0020,0xC2EC,0xB9C1,0xD06C,0xC774,0xAC70,0xB098,0x0020,0xC190,0xC0C1,0xB418,0xC5C8,0xAC70,0xB098,0x0020,0xB2E4,0xB978,0x0020,0xD30C,0xC77C,0xC774,0xC5B4,0xC11C,0x0020,0xC6D0,0xBCF8,0xC744,0x0020,0xBCF4,0xC874,0xD558,0xACE0,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xB9CC,0xB4E4,0xC9C0,0x0020,0xC54A,0xC558,0xC2B5,0xB2C8,0xB2E4,0x002E,0x0020,0xACC4,0xC18D,0xD558,0xB824,0xBA74,0x0020,0xD574,0xB2F9,0x0020,0xD30C,0xC77C,0xC744,0x0020,0xD655,0xC778,0xD574,0x0020,0xC62E,0xAE34,0x0020,0xB4A4,0x0020,0xC124,0xCE58,0xAE30,0xB97C,0x0020,0xB2E4,0xC2DC,0x0020,0xC2E4,0xD589,0xD574,0x0020,0xC8FC,0xC138,0xC694,0x002E))
        return [pscustomobject]@{
            Status = 'Preserved'
            InstallRoot = $InstallRoot
            LauncherScript = $null
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @($warnJson)
            Message = $msgJson
        }
    }

    $managedFiles = $managedFilesRes.Entries
    $managedShortcuts = $managedShortcutsRes.Entries
    $launcherPyPath = Join-Path $launcherDir 'ilson_launcher.py'
    $launcherUiPath = Join-Path $launcherDir 'windows_launcher_ui.ps1'
    $launcherIcoPath = Join-Path $launcherDir 'ilson.ico'

    # Pre-check all managed launcher files before writing anything or creating shortcuts.
    $plans = [ordered]@{}
    $plans['ilson_launcher.py'] = Test-IlsonManagedFilePlan $launcherPyPath $pyBytes $managedFiles 'ilson_launcher.py' $allowPosixLinks
    $plans['windows_launcher_ui.ps1'] = Test-IlsonManagedFilePlan $launcherUiPath $uiBytes $managedFiles 'windows_launcher_ui.ps1' $allowPosixLinks
    if ($icoBytes) {
        $plans['ilson.ico'] = Test-IlsonManagedFilePlan $launcherIcoPath $icoBytes $managedFiles 'ilson.ico' $allowPosixLinks
    }
    $fileConflicts = @()
    foreach ($k in $plans.Keys) {
        if ($plans[$k].Action -like 'Preserved*') {
            $fileConflicts += $k
        }
    }
    if ($fileConflicts.Count -gt 0) {
        foreach ($k in $plans.Keys) {
            if ($plans[$k].Action -like 'Preserved*') {
                $fileResults[$k] = $plans[$k].Action
            } elseif ($plans[$k].Action -eq 'UpToDate') {
                $fileResults[$k] = 'UpToDate'
            } else {
                $fileResults[$k] = 'SkippedConflict'
            }
        }
        $fNames = ($fileConflicts -join ', ')
        $warnFiles = (Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xB7F0,0xCC98,0x0020,0xD30C,0xC77C,0x0020,0xBCF4,0xC874,0xB428,0x0028,0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xBBF8,0xC0DD,0xC131,0x0029,0x003A,0x0020)) + $fNames
        $msgFiles = (Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xB7F0,0xCC98,0x0020,0xD30C,0xC77C,0x0028)) + $fNames + (Get-IlsonLauncherUnicodeText @(0x0029,0xC774,0x0020,0xC0AC,0xC6A9,0xC790,0x0020,0xD30C,0xC77C,0xC774,0xAC70,0xB098,0x0020,0xBCC0,0xACBD,0x00B7,0xC5F0,0xACB0,0xB418,0xC5B4,0x0020,0xC788,0xC5B4,0x0020,0xC6D0,0xBCF8,0xC744,0x0020,0xBCF4,0xC874,0xD558,0xACE0,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xB9CC,0xB4E4,0xC9C0,0x0020,0xC54A,0xC558,0xC2B5,0xB2C8,0xB2E4,0x002E,0x0020,0xACC4,0xC18D,0xD558,0xB824,0xBA74,0x0020,0xD574,0xB2F9,0x0020,0xD30C,0xC77C,0xC744,0x0020,0xC62E,0xAE30,0xAC70,0xB098,0x0020,0xC774,0xB984,0xC744,0x0020,0xBC14,0xAFBC,0x0020,0xB4A4,0x0020,0xC124,0xCE58,0xAE30,0xB97C,0x0020,0xB2E4,0xC2DC,0x0020,0xC2E4,0xD589,0xD574,0x0020,0xC8FC,0xC138,0xC694,0x002E))
        return [pscustomobject]@{
            Status = 'Preserved'
            InstallRoot = $InstallRoot
            LauncherScript = $null
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @($warnFiles)
            Message = $msgFiles
        }
    }

    [IO.Directory]::CreateDirectory($launcherDir) | Out-Null

    $fileResults['ilson_launcher.py'] = Write-IlsonManagedFile $launcherPyPath $pyBytes $managedFiles 'ilson_launcher.py' $allowPosixLinks
    $fileResults['windows_launcher_ui.ps1'] = Write-IlsonManagedFile $launcherUiPath $uiBytes $managedFiles 'windows_launcher_ui.ps1' $allowPosixLinks
    if ($icoBytes) {
        $fileResults['ilson.ico'] = Write-IlsonManagedFile $launcherIcoPath $icoBytes $managedFiles 'ilson.ico' $allowPosixLinks
    }
    Save-IlsonManagedJson $managedFilesPath $managedFiles

    if (-not $ShortcutWriter) {
        $ShortcutWriter = {
            param($Spec)
            $shell = New-Object -ComObject WScript.Shell
            $sc = $shell.CreateShortcut($Spec.Path)
            $sc.TargetPath = $Spec.TargetPath
            $sc.Arguments = $Spec.Arguments
            $sc.WorkingDirectory = $Spec.WorkingDirectory
            $sc.Description = $Spec.Description
            $sc.WindowStyle = $Spec.WindowStyle
            if ($Spec.IconLocation) { $sc.IconLocation = $Spec.IconLocation }
            $sc.Save()
        }
    }

    $pyTarget = Resolve-IlsonLauncherPythonTarget $PythonPath
    $openArgs = Format-IlsonShortcutArgs @('-X', 'utf8', $launcherPyPath)
    $settingsArgs = Format-IlsonShortcutArgs @('-X', 'utf8', $launcherPyPath, '--settings')
    $workDir = if ($env:USERPROFILE -and (Test-Path -LiteralPath $env:USERPROFILE -PathType Container)) { $env:USERPROFILE } else { $InstallRoot }
    $iconLoc = if (Test-Path -LiteralPath $launcherIcoPath -PathType Leaf) { $launcherIcoPath + ',0' } else { '' }

    if (-not $DesktopDir) { $DesktopDir = [Environment]::GetFolderPath('Desktop') }
    if (-not $StartMenuProgramsDir) { $StartMenuProgramsDir = [Environment]::GetFolderPath('Programs') }

    $desktopLnk = $null
    if ($DesktopDir -and (Test-Path -LiteralPath $DesktopDir -PathType Container) -and -not (Test-IlsonLauncherReparse $DesktopDir $true)) {
        $desktopLnkCandidate = Join-Path $DesktopDir ($appName + '.lnk')
        try {
            $res = Write-IlsonManagedShortcut -SlotKey 'desktop_open' -LnkPath $desktopLnkCandidate -TargetPath $pyTarget.TargetPath -Arguments $openArgs -WorkingDirectory $workDir -Description $descOpen -WindowStyle $pyTarget.WindowStyle -IconLocation $iconLoc -Managed $managedShortcuts -ShortcutWriter $ShortcutWriter
            $shortcutResults['desktop_open'] = $res.Status
            if ($res.Status -in @('Created', 'Updated', 'UpToDate')) { $desktopLnk = $res.Path }
        } catch {
            $shortcutResults['desktop_open'] = 'Failed'
            $null = $warnings.Add((Get-IlsonLauncherUnicodeText @(0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xC0DD,0xC131,0xC5D0,0x0020,0xC2E4,0xD328,0xD588,0xC2B5,0xB2C8,0xB2E4,0x003A,0x0020)) + $_.Exception.GetType().Name)
        }
    } else {
        $shortcutResults['desktop_open'] = 'SkippedUnavailable'
        $null = $warnings.Add((Get-IlsonLauncherUnicodeText @(0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xD3F4,0xB354,0xB97C,0x0020,0xCC3E,0xC744,0x0020,0xC218,0x0020,0xC5C6,0xAC70,0xB098,0x0020,0xC5F0,0xACB0,0x0020,0xACBD,0xB85C,0xC5EC,0xC11C,0x0020,0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xAC74,0xB108,0xB6F0,0xC5C8,0xC2B5,0xB2C8,0xB2E4,0x002E)))
    }

    $startOpenLnk = $null
    $startSettingsLnk = $null
    if ($StartMenuProgramsDir -and (Test-Path -LiteralPath $StartMenuProgramsDir -PathType Container) -and -not (Test-IlsonLauncherReparse $StartMenuProgramsDir $true)) {
        $startFolder = Join-Path $StartMenuProgramsDir $appName
        $folderSafe = $true
        $existingStartFolder = Get-Item -LiteralPath $startFolder -Force -ErrorAction SilentlyContinue
        if ($null -ne $existingStartFolder) {
            if ((Test-IlsonLauncherReparse $startFolder $false) -or -not (Test-Path -LiteralPath $startFolder -PathType Container)) {
                $folderSafe = $false
                $shortcutResults['start_open'] = 'PreservedExisting'
                $shortcutResults['start_settings'] = 'PreservedExisting'
                $null = $warnings.Add((Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xACBD,0xB85C,0xB97C,0x0020,0xBCC0,0xACBD,0xD558,0xC9C0,0x0020,0xC54A,0xACE0,0x0020,0xBCF4,0xC874,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E)))
            }
        } else {
            try { [IO.Directory]::CreateDirectory($startFolder) | Out-Null } catch {
                $folderSafe = $false
                $shortcutResults['start_open'] = 'Failed'
                $shortcutResults['start_settings'] = 'Failed'
                $null = $warnings.Add((Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xD3F4,0xB354,0xB97C,0x0020,0xB9CC,0xB4E4,0xC9C0,0x0020,0xBABB,0xD588,0xC2B5,0xB2C8,0xB2E4,0x003A,0x0020)) + $_.Exception.GetType().Name)
            }
        }
        if ($folderSafe) {
            $startOpenCandidate = Join-Path $startFolder ($appName + '.lnk')
            $startSettingsCandidate = Join-Path $startFolder ($settingsName + '.lnk')
            try {
                $r1 = Write-IlsonManagedShortcut -SlotKey 'start_open' -LnkPath $startOpenCandidate -TargetPath $pyTarget.TargetPath -Arguments $openArgs -WorkingDirectory $workDir -Description $descOpen -WindowStyle $pyTarget.WindowStyle -IconLocation $iconLoc -Managed $managedShortcuts -ShortcutWriter $ShortcutWriter
                $shortcutResults['start_open'] = $r1.Status
                if ($r1.Status -in @('Created', 'Updated', 'UpToDate')) { $startOpenLnk = $r1.Path }
            } catch {
                $shortcutResults['start_open'] = 'Failed'
                $null = $warnings.Add((Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC2E4,0xD589,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xC0DD,0xC131,0xC5D0,0x0020,0xC2E4,0xD328,0xD588,0xC2B5,0xB2C8,0xB2E4,0x003A,0x0020)) + $_.Exception.GetType().Name)
            }
            try {
                $r2 = Write-IlsonManagedShortcut -SlotKey 'start_settings' -LnkPath $startSettingsCandidate -TargetPath $pyTarget.TargetPath -Arguments $settingsArgs -WorkingDirectory $workDir -Description $descSettings -WindowStyle $pyTarget.WindowStyle -IconLocation $iconLoc -Managed $managedShortcuts -ShortcutWriter $ShortcutWriter
                $shortcutResults['start_settings'] = $r2.Status
                if ($r2.Status -in @('Created', 'Updated', 'UpToDate')) { $startSettingsLnk = $r2.Path }
            } catch {
                $shortcutResults['start_settings'] = 'Failed'
                $null = $warnings.Add((Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC124,0xC815,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xC0DD,0xC131,0xC5D0,0x0020,0xC2E4,0xD328,0xD588,0xC2B5,0xB2C8,0xB2E4,0x003A,0x0020)) + $_.Exception.GetType().Name)
            }
        }
    } else {
        $shortcutResults['start_open'] = 'SkippedUnavailable'
        $shortcutResults['start_settings'] = 'SkippedUnavailable'
        $null = $warnings.Add((Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xD504,0xB85C,0xADF8,0xB7A8,0x0020,0xD3F4,0xB354,0xB97C,0x0020,0xCC3E,0xC744,0x0020,0xC218,0x0020,0xC5C6,0xAC70,0xB098,0x0020,0xC5F0,0xACB0,0x0020,0xACBD,0xB85C,0xC5EC,0xC11C,0x0020,0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xAC74,0xB108,0xB6F0,0xC5C8,0xC2B5,0xB2C8,0xB2E4,0x002E)))
    }

    Save-IlsonManagedJson $managedShortcutsPath $managedShortcuts

    $readyStatuses = @('Created', 'Updated', 'UpToDate')
    $desktopReady = $shortcutResults['desktop_open'] -in $readyStatuses
    $startOpenReady = $shortcutResults['start_open'] -in $readyStatuses
    $startSettingsReady = $shortcutResults['start_settings'] -in $readyStatuses

    $availableLabels = @()
    if ($desktopReady) {
        $availableLabels += (Get-IlsonLauncherUnicodeText @(0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xC77C,0xC190,0x0020,0xC544,0xC774,0xCF58))
    }
    if ($startOpenReady -and $startSettingsReady) {
        $availableLabels += (Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC77C,0xC190,0x0020,0x002F,0x0020,0xC77C,0xC190,0x0020,0xC124,0xC815))
    } elseif ($startOpenReady) {
        $availableLabels += (Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC77C,0xC190))
    } elseif ($startSettingsReady) {
        $availableLabels += (Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC77C,0xC190,0x0020,0xC124,0xC815))
    }

    $unavailableLabels = @()
    if ($shortcutResults['desktop_open'] -eq 'SkippedUnavailable') {
        $unavailableLabels += (Get-IlsonLauncherUnicodeText @(0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xACBD,0xB85C,0x0020,0xC5C6,0xC74C))
    } elseif ($shortcutResults['desktop_open'] -eq 'Failed') {
        $unavailableLabels += (Get-IlsonLauncherUnicodeText @(0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xC0DD,0xC131,0x0020,0xC2E4,0xD328))
    }
    if ($shortcutResults['start_open'] -eq 'SkippedUnavailable' -or $shortcutResults['start_settings'] -eq 'SkippedUnavailable') {
        $unavailableLabels += (Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xACBD,0xB85C,0x0020,0xC5C6,0xC74C))
    } elseif ($shortcutResults['start_open'] -eq 'Failed' -or $shortcutResults['start_settings'] -eq 'Failed') {
        $unavailableLabels += (Get-IlsonLauncherUnicodeText @(0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC0DD,0xC131,0x0020,0xC2E4,0xD328))
    }

    $anyFailed = @($shortcutResults.Values | Where-Object { $_ -eq 'Failed' }).Count -gt 0
    $anySkipped = @($shortcutResults.Values | Where-Object { $_ -eq 'SkippedUnavailable' }).Count -gt 0
    $anyPreserved = @($shortcutResults.Values | Where-Object { $_ -like 'Preserved*' }).Count -gt 0
    $overall = if ($anyFailed -or $anySkipped) { 'Partial' } elseif ($anyPreserved) { 'Preserved' } else { 'Ready' }

    if ($overall -eq 'Ready') {
        $msg = Get-IlsonLauncherUnicodeText @(0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xC77C,0xC190,0x0020,0xC544,0xC774,0xCF58,0xACFC,0x0020,0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC77C,0xC190,0x0020,0x002F,0x0020,0xC77C,0xC190,0x0020,0xC124,0xC815,0xC744,0x0020,0xC900,0xBE44,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E)
    } elseif ($overall -eq 'Preserved') {
        if ($availableLabels.Count -gt 0) {
            $msg = (Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xBCF4,0xC874,0xD558,0xACE0,0x0020,0xC77C,0xC190,0x0020,0xB7F0,0xCC98,0xB97C,0x0020,0xC900,0xBE44,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E,0x0020,0xC9C0,0xAE08,0x0020,0xC0AC,0xC6A9,0xD560,0x0020,0xC218,0x0020,0xC788,0xB294,0x0020,0xACBD,0xB85C,0x003A,0x0020)) + ($availableLabels -join ', ') + '.'
        } else {
            $msg = Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xBCC0,0xACBD,0xD558,0xC9C0,0x0020,0xC54A,0xACE0,0x0020,0xADF8,0xB300,0xB85C,0x0020,0xBCF4,0xC874,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E,0x0020,0xC0C8,0x0020,0xC77C,0xC190,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xAC00,0x0020,0xD544,0xC694,0xD558,0xBA74,0x0020,0xAE30,0xC874,0x0020,0xD30C,0xC77C,0xC744,0x0020,0xC62E,0xAE34,0x0020,0xB4A4,0x0020,0xC124,0xCE58,0xAE30,0xB97C,0x0020,0xB2E4,0xC2DC,0x0020,0xC2E4,0xD589,0xD574,0x0020,0xC8FC,0xC138,0xC694,0x002E)
        }
    } else {
        $reasonPart = ($unavailableLabels -join ', ')
        if ($availableLabels.Count -gt 0) {
            $msg = (Get-IlsonLauncherUnicodeText @(0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xC77C,0xBD80,0xB9CC,0x0020,0xC900,0xBE44,0xB418,0xC5C8,0xC2B5,0xB2C8,0xB2E4,0x0028)) + $reasonPart + (Get-IlsonLauncherUnicodeText @(0x0029,0x002E,0x0020,0xC9C0,0xAE08,0x0020,0xC0AC,0xC6A9,0xD560,0x0020,0xC218,0x0020,0xC788,0xB294,0x0020,0xACBD,0xB85C,0x003A,0x0020)) + ($availableLabels -join ', ') + (Get-IlsonLauncherUnicodeText @(0x002E,0x0020,0xAE30,0xC874,0x0020,0xC124,0xCE58,0xB294,0x0020,0xC815,0xC0C1,0xC785,0xB2C8,0xB2E4,0x002E))
        } else {
            $msg = (Get-IlsonLauncherUnicodeText @(0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xB9CC,0xB4E4,0xC9C0,0x0020,0xBABB,0xD588,0xC2B5,0xB2C8,0xB2E4,0x0028)) + $reasonPart + (Get-IlsonLauncherUnicodeText @(0x0029,0x002E,0x0020,0xAE30,0xC874,0x0020,0xC124,0xCE58,0xB294,0x0020,0xC815,0xC0C1,0xC774,0xBA70,0x0020,0xC124,0xCE58,0xAE30,0xB97C,0x0020,0xB2E4,0xC2DC,0x0020,0xC2E4,0xD589,0xD558,0xAC70,0xB098,0x002C,0x0020,0xD544,0xC694,0xD558,0xBA74,0x0020,0xD130,0xBBF8,0xB110,0xC5D0,0xC11C,0x0020,0x0069,0x006C,0x0073,0x006F,0x006E,0x0020,0x006F,0x0070,0x0065,0x006E,0xC73C,0xB85C,0x0020,0xC5F4,0x0020,0xC218,0x0020,0xC788,0xC2B5,0xB2C8,0xB2E4,0x002E))
        }
    }

    return [pscustomobject]@{
        Status = $overall
        InstallRoot = $InstallRoot
        LauncherScript = $launcherPyPath
        DesktopShortcut = $desktopLnk
        StartMenuOpenShortcut = $startOpenLnk
        StartMenuSettingsShortcut = $startSettingsLnk
        Files = $fileResults
        Shortcuts = $shortcutResults
        Warnings = @($warnings)
        Message = $msg
    }
}
