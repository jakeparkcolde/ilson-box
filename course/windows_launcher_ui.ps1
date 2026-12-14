# Windows PowerShell 5.1 native Windows Forms UI for ilson Windows course edition.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[Windows.Forms.Application]::EnableVisualStyles()

$utf8 = New-Object Text.UTF8Encoding($false)
$pyExe = $env:ILSON_PYTHON_EXE
$launcherPy = $env:ILSON_LAUNCHER_PY
$installRoot = $env:ILSON_INSTALL_ROOT
$mode = if ($env:ILSON_LAUNCHER_MODE) { $env:ILSON_LAUNCHER_MODE } else { 'onboarding' }
$script:ready = ($env:ILSON_LAUNCHER_READY -eq '1')
$script:licOk = ($env:ILSON_LAUNCHER_LICENSE_PRESENT -eq '1')
$script:failedAct = $null
$script:busy = $false; $script:busyMsg = ''; $script:step = 0
$script:sw = [Diagnostics.Stopwatch]::StartNew()
$iconPath = $env:ILSON_LAUNCHER_ICON

function Quote-Arg([string]$v) {
    if ([string]::IsNullOrEmpty($v)) { return '""' }
    if ($v -notmatch '[\s"]') { return $v }
    $sb = New-Object Text.StringBuilder('"')
    $sl = 0
    foreach ($c in $v.ToCharArray()) {
        if ($c -eq '\') { $sl++ }
        elseif ($c -eq '"') { $null = $sb.Append('\', $sl * 2 + 1).Append('"'); $sl = 0 }
        else { if ($sl) { $null = $sb.Append('\', $sl); $sl = 0 }; $null = $sb.Append($c) }
    }
    if ($sl) { $null = $sb.Append('\', $sl * 2) }
    return $sb.Append('"').ToString()
}

function Pump-Ui {
    [Windows.Forms.Application]::DoEvents()
    if ($script:busy -and $script:sw.ElapsedMilliseconds -ge 450) {
        $script:sw.Restart(); $script:step = ($script:step + 1) % 3
        $statusLbl.Text = "진행 중: $script:busyMsg$('.' * ($script:step + 1))"
    }
}

function Fail([string]$s, [string]$n, [string]$d = '') {
    [pscustomobject]@{ ok=$false; exit_code=1; summary=$s; next_step=$n; detail=$d }
}

function Invoke-Helper([string[]]$ExtraArgs, [string]$Secret = $null) {
    $argsAll = @('-X', 'utf8', $launcherPy, '--install-root', $installRoot) + $ExtraArgs
    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = $pyExe
    $psi.Arguments = (@($argsAll | ForEach-Object { Quote-Arg $_ }) -join ' ')
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    $psi.RedirectStandardInput = ($null -ne $Secret)
    $psi.StandardOutputEncoding = $utf8; $psi.StandardErrorEncoding = $utf8
    $p = New-Object Diagnostics.Process; $p.StartInfo = $psi
    try {
        if (-not $p.Start()) { return Fail '실행기를 시작하지 못했습니다.' '설치 진단을 실행해 주세요.' }
        if ($null -ne $Secret) {
            $b = $utf8.GetBytes($Secret + "`n")
            try { $p.StandardInput.BaseStream.Write($b, 0, $b.Length); $p.StandardInput.BaseStream.Flush(); $p.StandardInput.Close() }
            finally { [Array]::Clear($b, 0, $b.Length) }
        }
        $outTask = $p.StandardOutput.ReadToEndAsync()
        $errTask = $p.StandardError.ReadToEndAsync()
        while (-not $p.WaitForExit(50)) { Pump-Ui }
        while (-not ($outTask.IsCompleted -and $errTask.IsCompleted)) { Pump-Ui; [Threading.Thread]::Sleep(20) }
        $outText = $outTask.GetAwaiter().GetResult()
        $errText = $errTask.GetAwaiter().GetResult()
        $t = $outText.Trim()
        if ($t) { try { return ($t | ConvertFrom-Json) } catch { } }
        return [pscustomobject]@{
            ok = ($p.ExitCode -eq 0); exit_code = $p.ExitCode
            summary = if ($p.ExitCode -eq 0) { '작업을 완료했습니다.' } else { '작업을 완료하지 못했습니다.' }
            next_step = if ($p.ExitCode -eq 0) { '' } else { '설치 진단을 실행한 뒤 다시 시도해 주세요.' }
            detail = ($outText + "`n" + $errText).Trim()
        }
    } catch {
        return Fail '작업 실행 중 오류가 발생했습니다.' '설치 상태를 확인한 뒤 다시 시도해 주세요.' $_.Exception.GetType().Name
    } finally { $p.Dispose() }
}

function Add-Ctrl($Parent, [string]$Type, [string]$Text, [int]$X, [int]$Y, [int]$W, [int]$H) {
    $c = New-Object ("Windows.Forms.$Type")
    $c.Text = $Text; $c.Location = New-Object Drawing.Point($X, $Y); $c.Size = New-Object Drawing.Size($W, $H)
    $Parent.Controls.Add($c); return $c
}
function Fnt([float]$s, [Drawing.FontStyle]$st = 'Regular') { New-Object Drawing.Font('Malgun Gothic', $s, $st) }
function Clr([int]$r, [int]$g, [int]$b) { [Drawing.Color]::FromArgb($r, $g, $b) }

function Show-LicensePrompt($Owner) {
    $d = New-Object Windows.Forms.Form
    $d.Text = '라이선스 등록 (선택)'; $d.ClientSize = New-Object Drawing.Size(440, 175)
    $d.StartPosition = 'CenterParent'; $d.FormBorderStyle = 'FixedDialog'; $d.MaximizeBox = $false; $d.MinimizeBox = $false
    $d.Font = Fnt 9.5
    $null = Add-Ctrl $d Label "시리얼을 붙여넣으세요.`r`n입력 내용은 화면·로그·파일에 노출되지 않습니다." 18 16 404 42
    $tb = Add-Ctrl $d TextBox '' 18 66 404 28; $tb.UseSystemPasswordChar = $true; $tb.MaxLength = 512
    $ok = Add-Ctrl $d Button '등록' 246 118 84 34; $ok.DialogResult = 'OK'
    $cc = Add-Ctrl $d Button '취소' 338 118 84 34; $cc.DialogResult = 'Cancel'
    $d.AcceptButton = $ok; $d.CancelButton = $cc
    $sec = $null
    try { if ($d.ShowDialog($Owner) -eq 'OK') { $sec = $tb.Text } }
    finally { $tb.Text = ''; $d.Dispose() }
    return $sec
}

$form = New-Object Windows.Forms.Form
$form.Text = if ($mode -eq 'settings') { '일손 설정' } else { '일손 시작' }
$form.ClientSize = New-Object Drawing.Size(520, 520)
$form.StartPosition = 'CenterScreen'; $form.FormBorderStyle = 'FixedDialog'; $form.MaximizeBox = $false
$form.Font = Fnt 9.5
$form.BackColor = Clr 248 250 252
if ($iconPath -and (Test-Path -LiteralPath $iconPath -PathType Leaf)) { try { $form.Icon = New-Object Drawing.Icon($iconPath) } catch { } }

$tLbl = Add-Ctrl $form Label '일손' 22 16 200 34
$tLbl.Font = Fnt 16 'Bold'
$tLbl.ForeColor = Clr 15 23 42
$sLbl = Add-Ctrl $form Label '명령어 없이 버튼으로 업무 화면을 열고 설정·진단을 할 수 있습니다.' 22 52 476 22
$sLbl.ForeColor = Clr 71 85 105
$statusLbl = Add-Ctrl $form Label '' 22 80 476 36
$statusLbl.ForeColor = Clr 30 64 175

function Update-Status {
    $l = if ($script:licOk) { '라이선스 등록됨' } else { '라이선스 미등록 (선택 사항 — 업무 화면은 바로 열 수 있습니다)' }
    $m = if ($script:ready) { '바로 열기 준비됨' } else { '첫 실행 안내' }
    $statusLbl.Text = "상태: $m  |  $l"
}
Update-Status

$btnOpen = Add-Ctrl $form Button '업무 화면 열기' 22 124 232 46
$btnOpen.Font = Fnt 10.5 'Bold'
$btnOpen.BackColor = Clr 15 23 42; $btnOpen.ForeColor = [Drawing.Color]::White; $btnOpen.FlatStyle = 'Flat'
$btnLocal = Add-Ctrl $form Button '로컬 화면 열기' 266 124 232 46
$btnLic = Add-Ctrl $form Button '라이선스 등록 (선택)' 22 182 232 38
$btnLearn = Add-Ctrl $form Button '학습 켜기 (선택)' 266 182 232 38
$btnDoc = Add-Ctrl $form Button '설치 진단 (문제 해결)' 22 230 232 38
$btnUpd = Add-Ctrl $form Button '업데이트' 266 230 232 38

$chkReady = Add-Ctrl $form CheckBox '다음부터 바탕화면 아이콘 클릭 시 바로 업무 화면 열기' 24 280 474 24
$chkReady.Checked = if ($mode -eq 'onboarding') { $true } else { $script:ready }
$hLbl = Add-Ctrl $form Label "설정은 시작 메뉴의 '일손 설정'에서 언제든 다시 열 수 있습니다." 24 306 474 20
$hLbl.ForeColor = Clr 100 116 139

$outBox = Add-Ctrl $form TextBox '' 22 334 476 126
$outBox.Multiline = $true; $outBox.ReadOnly = $true; $outBox.ScrollBars = 'Vertical'; $outBox.BackColor = [Drawing.Color]::White

$btnRetry = Add-Ctrl $form Button '다시 시도' 22 470 120 34; $btnRetry.Enabled = $false
$prog = Add-Ctrl $form ProgressBar '' 152 478 216 18
$prog.Style = 'Marquee'; $prog.MarqueeAnimationSpeed = 30; $prog.Visible = $false
$btnClose = Add-Ctrl $form Button '닫기' 378 470 120 34
$btns = @($btnOpen, $btnLocal, $btnLic, $btnLearn, $btnDoc, $btnUpd, $btnRetry, $btnClose)

function Set-Busy([bool]$Busy, [string]$Msg = '') {
    $script:busy = $Busy; $script:busyMsg = $Msg.TrimEnd('.'); $script:step = 0
    if ($Busy) { $script:sw.Restart() } else { $script:sw.Reset() }
    foreach ($b in $btns) { $b.Enabled = -not $Busy }
    $chkReady.Enabled = -not $Busy; $prog.Visible = $Busy; $form.UseWaitCursor = $Busy
    if ($Busy) { $statusLbl.Text = "진행 중: $script:busyMsg..."; if ($Msg) { $outBox.Text = $Msg } }
    else { $btnRetry.Enabled = ($null -ne $script:failedAct); Update-Status }
    [Windows.Forms.Application]::DoEvents()
}

function Ask-Yes([string]$t, [string]$m) {
    [Windows.Forms.MessageBox]::Show($form, $m, $t, [Windows.Forms.MessageBoxButtons]::YesNo, [Windows.Forms.MessageBoxIcon]::Question) -eq 'Yes'
}

function Show-Res($Res, [string]$Act) {
    $lines = @()
    if ($Res.summary) { $lines += $Res.summary }
    if (-not $Res.ok -and $Res.next_step) { $lines += ('다음 조치: ' + $Res.next_step) }
    if ($Res.detail) { $lines += ''; $lines += $Res.detail }
    $outBox.Text = ($lines -join "`r`n")
    $script:failedAct = if ($Res.ok) { $null } else { $Act }
    $btnRetry.Enabled = ($null -ne $script:failedAct)
}

function Run-Act([string]$Act) {
    if ($script:busy) { return }
    if ($Act -eq 'license-activate') {
        $sec = Show-LicensePrompt $form
        if ($null -eq $sec) { return }
        Set-Busy $true '라이선스를 확인하고 있습니다...'
        try {
            $r = Invoke-Helper @('--action', 'license-activate', '--json') $sec; $sec = ''
            if ($r.ok) { $script:licOk = $true; Update-Status }
            Show-Res $r 'license-activate'
        } finally { Set-Busy $false }
        return
    }
    if ($Act -eq 'learn-enable') {
        $q = "업무 이름·분류·제안이 이 PC의 볼트와 로컬 Git 이력에 남을 수 있습니다.`r`n계속하면 확인 창이 열리며, 직접 '확인'을 입력해 완료합니다.`r`n`r`n진행할까요?"
        if (-not (Ask-Yes '학습 켜기 확인' $q)) { return }
        Set-Busy $true '학습 켜기 확인 창을 실행하고 있습니다...'
        try { Show-Res (Invoke-Helper @('--action', 'learn-enable', '--confirm-learn', '--json')) 'learn-enable' } finally { Set-Busy $false }
        return
    }
    if ($Act -eq 'update') {
        if (-not (Ask-Yes '업데이트 확인' '고정된 공식 버전 기준으로 도우미 업데이트를 확인·실행할까요?')) { return }
        Set-Busy $true '업데이트를 확인하고 있습니다...'
        try { Show-Res (Invoke-Helper @('--action', 'update', '--json')) 'update' } finally { Set-Busy $false }
        return
    }
    $m = switch ($Act) { 'open' { '업무 화면을 열고 있습니다...' } 'open-local' { '로컬 화면을 열고 있습니다...' } 'doctor-install' { '설치 진단을 실행하고 있습니다...' } default { '실행 중...' } }
    $closeAfter = $false
    Set-Busy $true $m
    try {
        $r = Invoke-Helper @('--action', $Act, '--json')
        Show-Res $r $Act
        if ($Act -eq 'open' -and $r.ok) {
            if ($chkReady.Checked -and -not $script:ready) {
                $r2 = Invoke-Helper @('--set-ready', 'true', '--json')
                if ($r2.ok) { $script:ready = $true; Update-Status }
            }
            if ($mode -ne 'settings') { $closeAfter = $true }
        }
    } finally { Set-Busy $false }
    if ($closeAfter) { $form.Close() }
}

$btnOpen.Add_Click({ Run-Act 'open' })
$btnLocal.Add_Click({ Run-Act 'open-local' })
$btnLic.Add_Click({ Run-Act 'license-activate' })
$btnLearn.Add_Click({ Run-Act 'learn-enable' })
$btnDoc.Add_Click({ Run-Act 'doctor-install' })
$btnUpd.Add_Click({ Run-Act 'update' })
$btnRetry.Add_Click({ if (-not $script:busy -and $script:failedAct) { Run-Act $script:failedAct } })
$btnClose.Add_Click({ if (-not $script:busy) { $form.Close() } })
$form.Add_FormClosing({
    param($s, $e)
    if ($script:busy -and $e.CloseReason -ne 'WindowsShutDown') {
        $e.Cancel = $true; $script:sw.Restart(); $statusLbl.Text = '작업이 끝난 뒤 창을 닫아 주세요.'
    }
})
$chkReady.Add_Click({
    if ($script:busy) { return }
    if ($mode -eq 'settings' -or $script:ready) {
        Set-Busy $true '설정을 저장하고 있습니다...'
        try {
            $r = Invoke-Helper @('--set-ready', $(if ($chkReady.Checked) { 'true' } else { 'false' }), '--json')
            if ($r.ok) {
                $script:ready = $chkReady.Checked
                $outBox.Text = if ($script:ready) { '다음부터 바탕화면 아이콘으로 바로 업무 화면을 엽니다.' } else { '다음 실행 시 이 안내 화면을 먼저 엽니다.' }
            }
        } finally { Set-Busy $false }
    }
})

if ($env:ILSON_LAUNCHER_INIT_ERROR) {
    $outBox.Text = if ($env:ILSON_LAUNCHER_INIT_NEXT) { $env:ILSON_LAUNCHER_INIT_ERROR + "`r`n다음 조치: " + $env:ILSON_LAUNCHER_INIT_NEXT } else { $env:ILSON_LAUNCHER_INIT_ERROR }
    $script:failedAct = 'open'; $btnRetry.Enabled = $true
} else {
    $outBox.Text = "원하는 버튼을 눌러 시작하세요.`r`n창을 열기만 해서는 등록·학습·업데이트가 자동 실행되지 않습니다."
}
$form.Add_Shown({ $form.Activate() })
$null = $form.ShowDialog()
$form.Dispose()
