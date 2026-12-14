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
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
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
        if (Test-Path -LiteralPath $current) {
            if (Test-IlsonLauncherReparse $current $false) { return $false }
        }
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

function Get-IlsonManagedJson([string]$Path) {
    $map = @{}
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $map }
    if (Test-IlsonLauncherReparse $Path $false) { throw 'USER_MODIFIED' }
    try {
        $utf8 = New-Object Text.UTF8Encoding($false)
        $obj = ([IO.File]::ReadAllText($Path, $utf8) | ConvertFrom-Json)
        if ($obj -and $obj.entries) {
            foreach ($prop in $obj.entries.PSObject.Properties) { $map[$prop.Name] = $prop.Value }
        }
    } catch { return @{} }
    return $map
}

function Save-IlsonManagedJson([string]$Path, [hashtable]$Entries) {
    $utf8 = New-Object Text.UTF8Encoding($false)
    $ordered = [ordered]@{}
    foreach ($k in @($Entries.Keys | Sort-Object)) { $ordered[$k] = $Entries[$k] }
    $payload = [ordered]@{ schema = 1; entries = $ordered }
    $json = ($payload | ConvertTo-Json -Depth 5) + "`n"
    [IO.File]::WriteAllText($Path, $json, $utf8)
}

function Write-IlsonManagedFile([string]$Path, [byte[]]$Bytes, [hashtable]$Managed, [string]$Key, [bool]$AllowPosixLinks) {
    if (-not (Test-IlsonLauncherTreeSafe $Path $AllowPosixLinks)) { return 'PreservedUnsafePath' }
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $wantHash = ([BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '').ToLowerInvariant()) } finally { $sha.Dispose() }
    if (Test-Path -LiteralPath $Path) {
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return 'PreservedExisting' }
        $curHash = Get-IlsonLauncherSha256 $Path
        if ($curHash -eq $wantHash) {
            $Managed[$Key] = [ordered]@{ sha256 = $wantHash }
            return 'UpToDate'
        }
        $prev = if ($Managed.ContainsKey($Key)) { $Managed[$Key].sha256 } else { $null }
        if ($prev -and $prev -eq $curHash) {
            [IO.File]::WriteAllBytes($Path, $Bytes)
            $Managed[$Key] = [ordered]@{ sha256 = $wantHash }
            return 'Updated'
        }
        return 'PreservedUserModified'
    }
    $stream = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try { $stream.Write($Bytes, 0, $Bytes.Length) } finally { $stream.Dispose() }
    $Managed[$Key] = [ordered]@{ sha256 = $wantHash }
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
    if (Test-Path -LiteralPath $LnkPath) {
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
        return [pscustomobject]@{
            Status = 'SkippedNonWindows'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = @{}
            Shortcuts = @{}
            Warnings = @('Non-Windows host: desktop and Start Menu untouched.')
            Message = 'Skipped on non-Windows host'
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
        return [pscustomobject]@{
            Status = 'Failed'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @('Python executable missing or unsafe; run installer again or use ilson open.')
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
        return [pscustomobject]@{
            Status = 'Failed'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @('Launcher source payload unavailable.')
            Message = 'Launcher setup skipped: payload unavailable (CLI ilson still works).'
        }
    }

    $launcherDir = Join-Path $InstallRoot 'launcher'
    if (-not (Test-IlsonLauncherTreeSafe $launcherDir $allowPosixLinks)) {
        return [pscustomobject]@{
            Status = 'Failed'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @('Launcher directory path is redirected; preserved without changes.')
            Message = 'Launcher setup skipped: unsafe launcher path (CLI ilson still works).'
        }
    }
    if ((Test-Path -LiteralPath $launcherDir) -and -not (Test-Path -LiteralPath $launcherDir -PathType Container)) {
        return [pscustomobject]@{
            Status = 'Failed'
            InstallRoot = $InstallRoot
            DesktopShortcut = $null
            StartMenuOpenShortcut = $null
            StartMenuSettingsShortcut = $null
            Files = $fileResults
            Shortcuts = $shortcutResults
            Warnings = @('Existing file conflicts with launcher folder; preserved without changes.')
            Message = 'Launcher setup skipped: launcher path conflict (CLI ilson still works).'
        }
    }
    [IO.Directory]::CreateDirectory($launcherDir) | Out-Null

    $managedFilesPath = Join-Path $launcherDir 'managed-launcher.json'
    $managedFiles = Get-IlsonManagedJson $managedFilesPath
    $launcherPyPath = Join-Path $launcherDir 'ilson_launcher.py'
    $launcherUiPath = Join-Path $launcherDir 'windows_launcher_ui.ps1'
    $launcherIcoPath = Join-Path $launcherDir 'ilson.ico'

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

    $managedShortcutsPath = Join-Path $launcherDir 'managed-shortcuts.json'
    $managedShortcuts = Get-IlsonManagedJson $managedShortcutsPath

    if (-not $DesktopDir) { $DesktopDir = [Environment]::GetFolderPath('Desktop') }
    if (-not $StartMenuProgramsDir) { $StartMenuProgramsDir = [Environment]::GetFolderPath('Programs') }

    $desktopLnk = $null
    if ($DesktopDir -and (Test-Path -LiteralPath $DesktopDir -PathType Container) -and -not (Test-IlsonLauncherReparse $DesktopDir $true)) {
        $desktopLnk = Join-Path $DesktopDir ($appName + '.lnk')
        try {
            $res = Write-IlsonManagedShortcut -SlotKey 'desktop_open' -LnkPath $desktopLnk -TargetPath $pyTarget.TargetPath -Arguments $openArgs -WorkingDirectory $workDir -Description $descOpen -WindowStyle $pyTarget.WindowStyle -IconLocation $iconLoc -Managed $managedShortcuts -ShortcutWriter $ShortcutWriter
            $shortcutResults['desktop_open'] = $res.Status
        } catch {
            $shortcutResults['desktop_open'] = 'Failed'
            $null = $warnings.Add('Desktop shortcut failed: ' + $_.Exception.GetType().Name)
        }
    } else {
        $shortcutResults['desktop_open'] = 'SkippedUnavailable'
        $null = $warnings.Add('Desktop folder unavailable or redirected.')
    }

    $startOpenLnk = $null
    $startSettingsLnk = $null
    if ($StartMenuProgramsDir -and (Test-Path -LiteralPath $StartMenuProgramsDir -PathType Container) -and -not (Test-IlsonLauncherReparse $StartMenuProgramsDir $true)) {
        $startFolder = Join-Path $StartMenuProgramsDir $appName
        $folderSafe = $true
        if (Test-Path -LiteralPath $startFolder) {
            if ((Test-IlsonLauncherReparse $startFolder $false) -or -not (Test-Path -LiteralPath $startFolder -PathType Container)) {
                $folderSafe = $false
                $shortcutResults['start_open'] = 'PreservedExisting'
                $shortcutResults['start_settings'] = 'PreservedExisting'
                $null = $warnings.Add('Existing Start Menu path preserved without changes.')
            }
        } else {
            try { [IO.Directory]::CreateDirectory($startFolder) | Out-Null } catch {
                $folderSafe = $false
                $shortcutResults['start_open'] = 'Failed'
                $shortcutResults['start_settings'] = 'Failed'
                $null = $warnings.Add('Start Menu folder creation failed: ' + $_.Exception.GetType().Name)
            }
        }
        if ($folderSafe) {
            $startOpenLnk = Join-Path $startFolder ($appName + '.lnk')
            $startSettingsLnk = Join-Path $startFolder ($settingsName + '.lnk')
            try {
                $r1 = Write-IlsonManagedShortcut -SlotKey 'start_open' -LnkPath $startOpenLnk -TargetPath $pyTarget.TargetPath -Arguments $openArgs -WorkingDirectory $workDir -Description $descOpen -WindowStyle $pyTarget.WindowStyle -IconLocation $iconLoc -Managed $managedShortcuts -ShortcutWriter $ShortcutWriter
                $shortcutResults['start_open'] = $r1.Status
            } catch {
                $shortcutResults['start_open'] = 'Failed'
                $null = $warnings.Add('Start Menu open shortcut failed: ' + $_.Exception.GetType().Name)
            }
            try {
                $r2 = Write-IlsonManagedShortcut -SlotKey 'start_settings' -LnkPath $startSettingsLnk -TargetPath $pyTarget.TargetPath -Arguments $settingsArgs -WorkingDirectory $workDir -Description $descSettings -WindowStyle $pyTarget.WindowStyle -IconLocation $iconLoc -Managed $managedShortcuts -ShortcutWriter $ShortcutWriter
                $shortcutResults['start_settings'] = $r2.Status
            } catch {
                $shortcutResults['start_settings'] = 'Failed'
                $null = $warnings.Add('Start Menu settings shortcut failed: ' + $_.Exception.GetType().Name)
            }
        }
    } else {
        $shortcutResults['start_open'] = 'SkippedUnavailable'
        $shortcutResults['start_settings'] = 'SkippedUnavailable'
        $null = $warnings.Add('Start Menu Programs folder unavailable or redirected.')
    }

    Save-IlsonManagedJson $managedShortcutsPath $managedShortcuts

    $anyFailed = @($shortcutResults.Values | Where-Object { $_ -eq 'Failed' }).Count -gt 0
    $anyPreserved = @($shortcutResults.Values | Where-Object { $_ -like 'Preserved*' }).Count -gt 0
    $overall = if ($anyFailed) { 'Partial' } elseif ($anyPreserved) { 'Preserved' } else { 'Ready' }
    $msg = if ($overall -eq 'Ready') {
        Get-IlsonLauncherUnicodeText @(0xBC14,0xD0D5,0xD654,0xBA74,0x0020,0xC77C,0xC190,0x0020,0xC544,0xC774,0xCF58,0xACFC,0x0020,0xC2DC,0xC791,0x0020,0xBA54,0xB274,0x0020,0xC77C,0xC190,0x0020,0xC124,0xC815,0xC744,0x0020,0xC900,0xBE44,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E)
    } elseif ($overall -eq 'Preserved') {
        Get-IlsonLauncherUnicodeText @(0xAE30,0xC874,0x0020,0xBC14,0xB85C,0xAC00,0xAE30,0xB97C,0x0020,0xBCF4,0xC874,0xD558,0xACE0,0x0020,0xC77C,0xC190,0x0020,0xB7F0,0xCC98,0xB97C,0x0020,0xC900,0xBE44,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E)
    } else {
        Get-IlsonLauncherUnicodeText @(0xBC14,0xB85C,0xAC00,0xAE30,0x0020,0xC77C,0xBD80,0xB97C,0x0020,0xB9CC,0xB4E4,0xC9C0,0x0020,0xBABB,0xD588,0xC2B5,0xB2C8,0xB2E4,0x002E,0x0020,0xAE30,0xC874,0x0020,0xC124,0xCE58,0xB294,0x0020,0xC815,0xC0C1,0xC774,0xBA70,0x0020,0x0069,0x006C,0x0073,0x006F,0x006E,0x0020,0x006F,0x0070,0x0065,0x006E,0xC73C,0xB85C,0x0020,0xC2E4,0xD589,0xD558,0xAC70,0xB098,0x0020,0xC124,0xCE58,0xAE30,0xB97C,0x0020,0xB2E4,0xC2DC,0x0020,0xC2E4,0xD589,0xD574,0x0020,0xC8FC,0xC138,0xC694,0x002E)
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
