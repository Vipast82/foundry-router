#requires -version 7
<#
  capwin_smoke.ps1 - deterministic smoke test for tools\capture-window.ps1's
  no-focus top-of-z-order gate.
  Evidence: docs\progress\CAPWIN_EVIDENCE_RAW.log, steps 11.1-11.5 (this
  script appends its own stdout to the log as it runs). The size preflight
  reads tools\capwin.config.json (workDisplay); see the preflight below.

  TEST-ONLY tooling. Run ONCE, in a fresh process, from the project root:
      pwsh -NoProfile -File tools\capwin_smoke.ps1

  Structure: setup / run / verify / teardown in a try/finally that always
  kills OUR OWN test windows (solid-red WinForms windows, process pwsh;
  lifetime 10 minutes, killed in finally - never by a short timer). The
  Roblox Studio window is never moved, resized, activated, or closed.

  Design note (why the cases are shaped this way, and why 11.1's bar is what
  it is): the tool's initial plain raise (SetWindowPos HWND_TOP,
  SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE = 0x0013) beats any NON-topmost
  occluder. A work display often carries PERSISTENT topmost overlays
  (chat apps, CiceroUIWndFrame, OverlayWindow, IME windows). A
  plain raise can never beat a topmost overlay by design, so 'no escalation
  ever' is NOT a deterministic expectation here; 11.1 NOTEs when escalation
  fired (that relaxation is deliberate and kept). What IS deterministic, and
  is a HARD check in EVERY case: WINDOWRECT PRE == POST (in 11.4 the smoke
  reads Studio's rect itself, since that case runs no capture). The tool's
  hard geometry guard makes any raise-time rect change fatal:
  RAISE-GEOMETRY-CHANGED -> VALID=INVALID(window geometry changed by raise)
  -> exit 1. (A past shrink to 818x697 inside one capture was the tool's own
  SetWindowPos missing SWP_NOSIZE, NOT user activity; NO user-activity
  exception applies to windowrect-pre-post-equal.) Also hard in every capture case: focus
  untouched, clean capture, 0 red pixels, and TOPMOST - if it fired - never
  left held.
  Cases 11.2/11.3 use a TOPMOST red occluder so the escalation and the
  -NoEscalate gate-reject paths are exercised deterministically (a freshly
  created topmost window sits above every pre-existing topmost overlay, so
  the probe names OUR window first). The 11.2 initial-fail regex accepts
  negative probe coordinates (a display above the primary has a negative y range).

  Cases (max two attempts each - A4 timebox; a case that still fails is
  reported NOT PROVEN with its raw output):
    11.1  ordinary occluder (non-topmost) + default capture
          -> cleared (plain raise, or the designed escalation when a
          persistent topmost overlay defeats it - NOTE'd), VALID=OK, focus
          untouched, WINDOWRECT PRE == POST (HARD), 0 red pixels, TOPMOST
          never left held
    11.2  escalation (topmost occluder) + default capture
          -> TOP-PRE FAIL naming pwsh, retry, RAISE TOPMOST HELD, TOP-PRE
             PASS, VALID=OK, FOREGROUND unchanged, WINDOWRECT PRE==POST,
             0 pure-red pixels, Studio NOTOPMOST afterwards, occluder alive
    11.3  gate rejects (topmost occluder) + -NoEscalate
          -> VALID=INVALID(occluded by pwsh ...), ACTION line, exit 1,
             no new file in the output folder, WINDOWRECT PRE == POST
             (HARD - the tool prints POST on this early-exit path too)
    11.4  Test-TopUnoccluded (from capwin-lib) directly on Studio:
             occluder present -> reason=occluded + our occluder's handle
             absent          -> ok (or only a non-test window named)
             (no capture in this case; HARD: Studio's own rect unchanged
              across the case, read by the smoke itself)
    11.5  baseline (no test occluder; an "other app" window foreground on
          the primary display) + default capture
          -> VALID=OK, FOREGROUND unchanged, escalation NOTE'd,
             WINDOWRECT PRE == POST (HARD), Studio NOTOPMOST afterwards
#>
param(
    [string]$OutDir = ""
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $repo "docs/progress/shots" }
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$script:logPath = Join-Path $repo "docs/progress/CAPWIN_EVIDENCE_RAW.log"
$captureScript = Join-Path $PSScriptRoot "capture-window.ps1"
$script:pwshExe = (Get-Process -Id $PID).Path
$runStamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

function Say([string]$Msg) {
    Write-Host $Msg
    try {
        # Append LF BYTES only: Add-Content on Windows normalises
        # appended lines to CRLF and re-CRLF'd the whole evidence log. The log
        # is LF; git diff --stat must keep matching --ignore-cr-at-eol.
        [System.IO.File]::AppendAllText($script:logPath, (($Msg -replace "`r`n", "`n") + "`n"), [System.Text.UTF8Encoding]::new($false))
    } catch { }
}
$script:caseOk = $true
$script:windows = New-Object System.Collections.Generic.List[object]

. (Join-Path $PSScriptRoot "capwin-lib.ps1")
# ---- throwaway WinForms helper (written to $env:TEMP, never committed) ------
$script:helperPath = Join-Path $env:TEMP ("capwin_helper_{0}.ps1" -f $PID)
$helperSource = @'
param(
    [Parameter(Mandatory = $true)][string]$Title,
    [string]$HandleFile,
    [int]$X = 0, [int]$Y = 0, [int]$W = 800, [int]$H = 500,
    [int]$R = 220, [int]$G = 20, [int]$B = 20,
    [switch]$TopMost,
    [switch]$TakeForeground
)
Add-Type -Namespace CapWinSmoke -Name Dpi -MemberDefinition '
[DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);'
[void][CapWinSmoke.Dpi]::SetThreadDpiAwarenessContext([IntPtr]::new(-4))
Add-Type -Namespace CapWinSmoke -Name Win32 -MemberDefinition '
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$f = New-Object System.Windows.Forms.Form
$f.Text = $Title
$f.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedSingle
$f.BackColor = [System.Drawing.Color]::FromArgb($R, $G, $B)
$f.StartPosition = [System.Windows.Forms.FormStartPosition]::Manual
[void]$f.Handle
$f.Location = New-Object System.Drawing.Point($X, $Y)
$f.Size = New-Object System.Drawing.Size($W, $H)
$f.TopMost = [bool]$TopMost
$timer = New-Object System.Windows.Forms.Timer   # 10-minute lifetime safety net
$timer.Interval = 600000
$timer.Tick += { $f.Close() }
$timer.Start()
$f.Show()
Set-Content -LiteralPath $HandleFile -Value $f.Handle.ToInt64() -Encoding ascii
if ($TakeForeground) {
    Start-Sleep -Milliseconds 400
    [void][CapWinSmoke.Win32]::SetForegroundWindow($f.Handle)
}
Write-Output ("SMOKEHELPER handle={0} title='{1}' topmost={2} pos={3},{4} size={5}x{6}" -f $f.Handle.ToInt64(), $f.Text, $f.TopMost, $f.Location.X, $f.Location.Y, $f.Size.Width, $f.Size.Height)
[System.Windows.Forms.Application]::Run($f)
'@
Set-Content -LiteralPath $script:helperPath -Value $helperSource -Encoding ascii

# ---- test-window lifecycle ----------------------------------------------------
function Start-TestWindow([string]$Title, [string]$Kind, [int]$X, [int]$Y, [int]$W, [int]$H, [switch]$TopMost, [switch]$TakeForeground) {
    $handleFile = Join-Path $env:TEMP ("capwin_smoke_{0}_{1}_handle.txt" -f $PID, $Kind)
    $null = Remove-Item $handleFile -ErrorAction SilentlyContinue
    $argList = @("-NoProfile", "-STA", "-File", $script:helperPath, "-Title", $Title, "-HandleFile", $handleFile, "-X", $X, "-Y", $Y, "-W", $W, "-H", $H)
    if ($TopMost) { $argList += "-TopMost" }
    if ($TakeForeground) { $argList += "-TakeForeground" }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $script:pwshExe
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    foreach ($a in $argList) { $psi.ArgumentList.Add($a) }
    $proc = [System.Diagnostics.Process]::Start($psi)
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while (-not (Test-Path -LiteralPath $handleFile) -and $sw.Elapsed.TotalSeconds -lt 20) { Start-Sleep -Milliseconds 200 }
    if (-not (Test-Path -LiteralPath $handleFile)) {
        $errText = ""
        try { $errText = $proc.StandardError.ReadToEnd() } catch { }
        throw ("helper for '{0}' did not report a handle within 20 s (stderr: {1})" -f $Title, $errText)
    }
    $handle = [IntPtr]::Parse(((Get-Content -LiteralPath $handleFile -Raw) -as [string]).Trim())
    $script:windows.Add(@{ Proc = $proc; Handle = $handle; Title = $Title; Kind = $Kind }) | Out-Null
    Say ("SETUP window '{0}' kind={1} handle={2} pid={3} topmost={4} pos=({5},{6}) size={7}x{8}" -f $Title, $Kind, $handle.ToInt64(), $proc.Id, $TopMost.IsPresent, $X, $Y, $W, $H)
    Start-Sleep -Milliseconds 700   # let it paint before anything is measured
    return $handle
}
# ---- capture runner + pixel probes --------------------------------------------
function Invoke-Capture([string]$Name, [switch]$NoEscalate) {
    $out = Join-Path $script:OutDir "$Name.png"
    $argList = @("-NoProfile", "-File", $script:captureScript, "-Process", "RobloxStudio", "-Evidence", "-Out", $out, "-Name", $Name, "-SettleMs", "300")
    if ($NoEscalate) { $argList += "-NoEscalate" }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $script:pwshExe
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    foreach ($a in $argList) { $psi.ArgumentList.Add($a) }
    $proc = [System.Diagnostics.Process]::Start($psi)
    $stdout = $proc.StandardOutput.ReadToEnd()
    $stderr = $proc.StandardError.ReadToEnd()
    [void]$proc.WaitForExit()
    return @{ Code = $proc.ExitCode; Out = $out; Stdout = $stdout; Stderr = $stderr }
}
function Show-CaptureOutput([string]$Tag, $C) {
    Say ("--- {0} capture exit={1} (raw stdout) ---" -f $Tag, $C.Code)
    foreach ($line in ($C.Stdout -split "`r?`n")) { Say ("| {0}" -f $line) }
    if ($C.Stderr) { foreach ($line in ($C.Stderr -split "`r?`n")) { Say ("| [stderr] {0}" -f $line) } }
}
function Count-RedPixels([string]$Path) {
    $img = [System.Drawing.Image]::FromFile($Path)
    try {
        $bmp = New-Object System.Drawing.Bitmap($img)
        try {
            $region = [System.Drawing.Rectangle]::new(0, 0, $bmp.Width, $bmp.Height)
            $locked = $bmp.LockBits($region, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
            $buf = New-Object byte[] ($locked.Stride * $bmp.Height)
            [System.Runtime.InteropServices.Marshal]::Copy($locked.Scan0, $buf, 0, $buf.Length) | Out-Null
            $bmp.UnlockBits($locked)
            $stride = $locked.Stride
            $count = 0; $minX = [int]::MaxValue; $minY = [int]::MaxValue; $maxX = -1; $maxY = -1
            for ($y = 0; $y -lt $bmp.Height; $y += 2) {
                for ($x = 0; $x -lt $bmp.Width; $x += 2) {
                    $i = $y * $stride + $x * 4
                    if (([int]$buf[$i + 2] -gt 200) -and ([int]$buf[$i + 1] -lt 40) -and ([int]$buf[$i] -lt 40)) {
                        $count++
                        if ($x -lt $minX) { $minX = $x }
                        if ($y -lt $minY) { $minY = $y }
                        if ($x -gt $maxX) { $maxX = $x }
                        if ($y -gt $maxY) { $maxY = $y }
                    }
                }
            }
            if ($count -eq 0) { return @{ Count = 0; Detail = "0 pure-red pixels (R>200, G<40, B<40; sampled every 2px)" } }
            return @{ Count = $count; Detail = ("{0} pure-red pixels, bbox ({1},{2})..({3},{4}); sampled every 2px" -f $count, $minX, $minY, $maxX, $maxY) }
        } finally { $bmp.Dispose() }
    } finally { $img.Dispose() }
}
function Measure-ScreenRed([int]$Cx, [int]$Cy, [int]$Size = 24) {
    $bmp = New-Object System.Drawing.Bitmap($Size, $Size)
    try {
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.CopyFromScreen($Cx, $Cy, 0, 0, $bmp.Size)
        $g.Dispose()
        $region = [System.Drawing.Rectangle]::new(0, 0, $Size, $Size)
        $locked = $bmp.LockBits($region, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
        $buf = New-Object byte[] ($locked.Stride * $Size)
        [System.Runtime.InteropServices.Marshal]::Copy($locked.Scan0, $buf, 0, $buf.Length) | Out-Null
        $bmp.UnlockBits($locked)
        $stride = $locked.Stride
        $count = 0
        for ($y = 0; $y -lt $Size; $y++) {
            for ($x = 0; $x -lt $Size; $x++) {
                $i = $y * $stride + $x * 4
                if (([int]$buf[$i + 2] -gt 200) -and ([int]$buf[$i + 1] -lt 40) -and ([int]$buf[$i] -lt 40)) { $count++ }
            }
        }
        return $count
    } finally { $bmp.Dispose() }
}
function Stop-Kind([string]$Kind) {
    foreach ($w in @($script:windows | Where-Object { $_.Kind -eq $Kind })) {
        try {
            if ($w.Proc -and -not $w.Proc.HasExited) { $w.Proc.Kill(); [void]$w.Proc.WaitForExit(5000) }
        } catch { }
        $alive = "unknown"
        try { $alive = [CapWin]::IsWindow($w.Handle) } catch { }
        Say ("TEARDOWN '{0}' (kind {1}) killed; IsWindow after={2}" -f $w.Title, $Kind, $alive)
        $script:windows.Remove($w) | Out-Null
    }
}
function Stop-AllTestWindows {
    foreach ($k in @("a0", "a", "b", "c", "d")) { Stop-Kind $k }
}
function Get-IsTopmost([IntPtr]$h) { return (([CapWin]::GetWindowLong($h, -20) -band 8) -ne 0) }
function Get-WindowRectLine([string]$Text, [string]$Which) {
    $m = [regex]::Match($Text, ("WINDOWRECT {0} L=(-?\d+) T=(-?\d+) R=(-?\d+) B=(-?\d+) \((-?\d+)x(-?\d+)\) maximized=\S+" -f [regex]::Escape($Which)))
    if ($m.Success) { return $m }
    return $null
}
function Test-RectsEqual($a, $b) {
    return ($null -ne $a) -and ($null -ne $b) -and ($a.Success) -and ($b.Success) -and
        ($a.Groups[1].Value -eq $b.Groups[1].Value) -and ($a.Groups[2].Value -eq $b.Groups[2].Value) -and
        ($a.Groups[3].Value -eq $b.Groups[3].Value) -and ($a.Groups[4].Value -eq $b.Groups[4].Value)
}
function Check([string]$CaseId, [string]$Label, [bool]$Ok, [string]$Detail = "") {
    if (-not $Ok) { $script:caseOk = $false }
    $line = "SMOKE-CHECK {0} {1} = {2}" -f $CaseId, $Label, $(if ($Ok) { "PASS" } else { "FAIL" })
    if ($Detail) { $line += " ($Detail)" }
    Say $line
}
function Run-Case([string]$CaseId, [string]$Desc, [scriptblock]$Body) {
    Say ("=== SMOKE CASE {0}: {1} ===" -f $CaseId, $Desc)
    for ($attempt = 1; $attempt -le 2; $attempt++) {
        $script:caseOk = $true
        Say ("--- {0} attempt {1}/2 ---" -f $CaseId, $attempt)
        try {
            [void](& $Body $attempt)
        } catch {
            $script:caseOk = $false
            Say ("SMOKE {0} attempt {1} threw: {2}" -f $CaseId, $attempt, $_.Exception.Message)
        }
        if ($script:caseOk) {
            Say ("SMOKE-VERDICT {0} = PASS (attempt {1})" -f $CaseId, $attempt)
            return $true
        }
        Say ("SMOKE {0} attempt {1} incomplete - retrying" -f $CaseId, $attempt)
    }
    Say ("SMOKE-VERDICT {0} = NOT PROVEN (2 attempts failed)" -f $CaseId)
    return $false
}

# ================================ main =========================================
Say ("## Steps 11.1-11.5 - capwin_smoke.ps1 (run $runStamp)" -f $runStamp)
Say "CMD: pwsh -NoProfile -File tools\capwin_smoke.ps1 (fresh process; this section is its stdout, appended live)"
Say ""

try {
    # ---- setup: find Studio, verify it is on the work display ----------------
    $studio = $null
    foreach ($name in @("RobloxStudio", "RobloxStudioBeta")) {
        $found = @(Get-Process -Name $name -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero })
        if ($found) { $studio = $found[0]; break }
    }
    if (-not $studio) { Say "SMOKE-ABORT: no Roblox Studio window with a main window handle"; exit 1 }
    $hStudio = $studio.MainWindowHandle
    $rect = New-Object CapWin+RECT
    [void][CapWin]::GetWindowRect($hStudio, [ref]$rect)
    $sw_ = $rect.Right - $rect.Left
    $sh_ = $rect.Bottom - $rect.Top
    Say ("SETUP studio title='{0}' process={1} handle={2} rect=({3},{4})-({5},{6}) {7}x{8} maximized={9}" -f
        $studio.MainWindowTitle, $studio.Name, $hStudio.ToInt64(), $rect.Left, $rect.Top, $rect.Right, $rect.Bottom, $sw_, $sh_, [CapWin]::IsZoomed($hStudio))

    $mons = Get-Monitors
    $cfgPath = Join-Path $PSScriptRoot "capwin.config.json"
    if (-not (Test-Path -LiteralPath $cfgPath)) { Say "SMOKE-ABORT: tools\capwin.config.json missing"; exit 1 }
    $workCfg = (Get-Content -LiteralPath $cfgPath -Raw | ConvertFrom-Json).workDisplay
    $workIdxObj = Find-WorkDisplayIndex $mons $workCfg
    $cx = ($rect.Left + $rect.Right) / 2
    $cy = ($rect.Top + $rect.Bottom) / 2
    $studioMon = -1
    for ($i = 0; $i -lt $mons.Count; $i++) {
        $m = $mons[$i]
        if (($cx -ge $m.rc.Left) -and ($cx -lt $m.rc.Right) -and ($cy -ge $m.rc.Top) -and ($cy -lt $m.rc.Bottom)) { $studioMon = $i; break }
    }
    if ($workIdxObj.Index -lt 0 -or $studioMon -ne $workIdxObj.Index) {
        Say ("SMOKE-ABORT: Studio (monitor {0}) is not on the work display (monitor {1}) - refusing to run; the tool never moves windows between displays" -f $studioMon, $workIdxObj.Index)
        exit 1
    }
    Say ("SETUP studio on work display (window monitor index {0} == work display index {1})" -f $studioMon, $workIdxObj.Index)
    # Preflight: the full maximized rect on the work display (capwin.config.json workDisplay)
    # is about (width + 18) x (height - 22) with a bottom taskbar (GetWindowRect incl. the
    # ~8 px invisible border; e.g. 2578x1418 on 2560x1440). Any other size means the window
    # was not maximized - only the owner can fix that, so abort instead of capturing a wrong
    # frame. Adjust the expected numbers if the taskbar sits elsewhere.
    $expW = [int]$workCfg.width + 18
    $expH = [int]$workCfg.height - 22
    if (($sw_ -lt ($expW - 8)) -or ($sw_ -gt ($expW + 8)) -or ($sh_ -lt ($expH - 8)) -or ($sh_ -gt ($expH + 8))) {
        Say ("SMOKE-ABORT: Studio rect {0}x{1} is not the full maximized work-display size (~{2}x{3}) - only the owner can maximise it; refusing to run" -f $sw_, $sh_, $expW, $expH)
        exit 1
    }

    # red geometry: the centre 50%x55% of the Studio rect
    $redX = $rect.Left + [int](0.25 * $sw_)
    $redY = $rect.Top + [int](0.20 * $sh_)
    $redW = [int](0.50 * $sw_)
    $redH = [int](0.55 * $sh_)
    $redCX = $redX + [int]($redW / 2)
    $redCY = $redY + [int]($redH / 2)

    # primary display (for APPB - the "other app" window; never over Studio)
    $primaryMon = $mons[0]
    for ($i = 0; $i -lt $mons.Count; $i++) { if ($mons[$i].primary) { $primaryMon = $mons[$i]; break } }
    $appbX = $primaryMon.rc.Left + 120
    $appbY = $primaryMon.rc.Top + 120

    $verdicts = @{}
    # ---- 11.1 ordinary (non-topmost) occluder: the plain raise must win ------
    $caseA0 = {
        param($attempt)
        $hRed = Start-TestWindow -Title "CAPWIN-SMOKE-RED" -Kind "a0" -X $redX -Y $redY -W $redW -H $redH
        $preRed = Measure-ScreenRed $redCX $redCY 24
        Check "11.1" "occluder-visible-before-capture" ($preRed -gt 100) ("pure-red pixels at red window centre: {0}" -f $preRed)
        $c = Invoke-Capture "capwin_smoke_a0_plain"
        Show-CaptureOutput "11.1" $c
        Check "11.1" "exit-code-0" ($c.Code -eq 0)
        Check "11.1" "valid-ok" ($c.Stdout -match "VALID=OK")
        Check "11.1" "plain-raise-happened" ($c.Stdout -match "RAISE hwnd=TOP noactivate returned=True")
        Check "11.1" "no-raise-geometry-changed" ($c.Stdout -notmatch "RAISE-GEOMETRY-CHANGED")
        if ($c.Stdout -match "RAISE hwnd=TOPMOST") {
            Say "NOTE 11.1: escalation fired (the plain raise did not clear on its own - persistent topmost overlay on the work display, or window activity; escalation is the tool's designed 11.2 path)"
            Check "11.1" "topmost-restored-if-escalated" ($c.Stdout -match "RAISE hwnd=NOTOPMOST \(restore after blit, noactivate\) returned=True")
        }
        Check "11.1" "top-pre-pass" ($c.Stdout -match "VALIDITY TOP-PRE points=\d+ occluded=0 cloaked=0 visible=1 PASS")
        Check "11.1" "foreground-unchanged" ($c.Stdout -match "VALIDITY FOREGROUND before=(\S+) after=\1 \(equal")
        $rPre = Get-WindowRectLine $c.Stdout "PRE"
        $rPost = Get-WindowRectLine $c.Stdout "POST"
        Check "11.1" "windowrect-pre-post-equal" (Test-RectsEqual $rPre $rPost)
        $redStats = Count-RedPixels $c.Out
        Check "11.1" "red-pixels-in-capture-0" ($redStats.Count -eq 0) $redStats.Detail
        Check "11.1" "occluder-alive-after" ([CapWin]::IsWindow($hRed))
        Check "11.1" "studio-notopmost-after" (-not (Get-IsTopmost $hStudio))
        Stop-Kind "a0"
    }
    $verdicts["11.1"] = Run-Case "11.1" "ordinary non-topmost occluder + default capture (cleared, focus + geometry untouched, TOPMOST never left held)" $caseA0
    # ---- 11.2 escalation wins (topmost occluder) ------------------------------
    $caseA = {
        param($attempt)
        $hRed = Start-TestWindow -Title "CAPWIN-SMOKE-RED" -Kind "a" -X $redX -Y $redY -W $redW -H $redH -TopMost
        Start-Sleep -Milliseconds 300
        $preRed = Measure-ScreenRed $redCX $redCY 24
        Check "11.2" "occluder-visible-before-capture" ($preRed -gt 100) ("pure-red pixels at red window centre: {0}" -f $preRed)
        $c = Invoke-Capture "capwin_smoke_a_escalate"
        Show-CaptureOutput "11.2" $c
        Check "11.2" "exit-code-0" ($c.Code -eq 0)
        Check "11.2" "top-pre-initial-fail-named" ($c.Stdout -match "VALIDITY TOP-PRE FAIL \(point -?\d+,-?\d+: occluded by pwsh 'CAPWIN-SMOKE-RED' handle \d+\) - retrying after 500 ms")
        Check "11.2" "topmost-escalation-held" ($c.Stdout -match "RAISE hwnd=TOPMOST noactivate HELD returned=True")
        Check "11.2" "no-raise-geometry-changed" ($c.Stdout -notmatch "RAISE-GEOMETRY-CHANGED")
        Check "11.2" "top-pre-pass-after-escalation" ($c.Stdout -match "VALIDITY TOP-PRE points=\d+ occluded=0 cloaked=0 visible=1 PASS")
        Check "11.2" "valid-ok" ($c.Stdout -match "VALID=OK")
        Check "11.2" "foreground-unchanged" ($c.Stdout -match "VALIDITY FOREGROUND before=(\S+) after=\1 \(equal")
        $rPre = Get-WindowRectLine $c.Stdout "PRE"
        $rPost = Get-WindowRectLine $c.Stdout "POST"
        Check "11.2" "windowrect-pre-post-equal" (Test-RectsEqual $rPre $rPost)
        Check "11.2" "notopmost-restored-after-blit" ($c.Stdout -match "RAISE hwnd=NOTOPMOST \(restore after blit, noactivate\) returned=True")
        $redStats = Count-RedPixels $c.Out
        Check "11.2" "red-pixels-in-capture-0" ($redStats.Count -eq 0) $redStats.Detail
        Check "11.2" "studio-notopmost-after" (-not (Get-IsTopmost $hStudio))
        Check "11.2" "occluder-alive-after" ([CapWin]::IsWindow($hRed))
        Stop-Kind "a"
    }
    $verdicts["11.2"] = Run-Case "11.2" "topmost occluder + default capture (escalation wins: FAIL -> retry -> TOPMOST HELD -> PASS)" $caseA
    # ---- 11.3 gate rejects (-NoEscalate, topmost occluder) ---------------------
    $caseB = {
        param($attempt)
        $hRed = Start-TestWindow -Title "CAPWIN-SMOKE-RED" -Kind "b" -X $redX -Y $redY -W $redW -H $redH -TopMost
        Start-Sleep -Milliseconds 300
        $filesBefore = @(Get-ChildItem -LiteralPath $OutDir -File | Select-Object -ExpandProperty Name | Sort-Object)
        $c = Invoke-Capture "capwin_smoke_b_gate" -NoEscalate
        Show-CaptureOutput "11.3" $c
        $filesAfter = @(Get-ChildItem -LiteralPath $OutDir -File | Select-Object -ExpandProperty Name | Sort-Object)
        Check "11.3" "exit-code-1" ($c.Code -eq 1)
        Check "11.3" "invalid-occluded-named" ($c.Stdout -match "VALID=INVALID\(occluded by pwsh 'CAPWIN-SMOKE-RED' handle \d+\)")
        Check "11.3" "escalation-skipped" ($c.Stdout -match "ESCALATION SKIPPED \(-NoEscalate, test-only\)")
        Check "11.3" "action-line" ($c.Stdout -match "ACTION: 'CAPWIN-SMOKE-RED' \(process pwsh, handle \d+\) sits over the target and escalation was disabled")
        Check "11.3" "no-topmost-raised" ($c.Stdout -notmatch "RAISE hwnd=TOPMOST")
        Check "11.3" "no-raise-geometry-changed" ($c.Stdout -notmatch "RAISE-GEOMETRY-CHANGED")
        $rPre = Get-WindowRectLine $c.Stdout "PRE"
        $rPost = Get-WindowRectLine $c.Stdout "POST"
        Check "11.3" "windowrect-pre-post-equal" (Test-RectsEqual $rPre $rPost)
        $newFiles = @($filesAfter | Where-Object { $filesBefore -notcontains $_ })
        Check "11.3" "no-new-file-in-output-folder" ($newFiles.Count -eq 0) ("new files: {0}" -f ($newFiles -join ", "))
        Check "11.3" "studio-notopmost-after" (-not (Get-IsTopmost $hStudio))
    }
    $verdicts["11.3"] = Run-Case "11.3" "topmost occluder + -NoEscalate (gate rejects, exit 1, nothing saved)" $caseB

    # ---- 11.4 probe: Test-TopUnoccluded directly from the lib ------------------
    $caseC = {
        param($attempt)
        Stop-Kind "a0"
        Stop-Kind "a"
        Stop-Kind "b"   # clean leftovers from 11.3 (no-op if already torn down)
        # 11.4 runs no capture - its geometry guarantee is that the probes
        # never touch the window rect: read it before and after the case.
        $rectBefore = New-Object CapWin+RECT
        [void][CapWin]::GetWindowRect($hStudio, [ref]$rectBefore)
        $hRed = Start-TestWindow -Title "CAPWIN-SMOKE-RED" -Kind "c" -X $redX -Y $redY -W $redW -H $redH -TopMost
        Start-Sleep -Milliseconds 300
        $r1 = Test-TopUnoccluded $hStudio
        $hitRoot1 = [IntPtr]::Zero
        if ($r1.hit -ne [IntPtr]::Zero) { $hitRoot1 = [CapWin]::GetAncestor($r1.hit, 2) }
        Say ("PROBE with-occluder: ok={0} reason='{1}' hit={2} hitRoot={3} hitProcess='{4}' hitTitle='{5}' hitPid={6}" -f
            $r1.ok, $r1.reason, $r1.hit.ToInt64(), $hitRoot1.ToInt64(), $r1.hitProcess, $r1.hitTitle, $r1.hitPid)
        Check "11.4" "probe-reason-occluded" ($r1.reason -eq "occluded")
        Check "11.4" "probe-hit-is-our-occluder" (($hitRoot1 -ne [IntPtr]::Zero) -and ($hitRoot1 -eq $hRed)) ("hitRoot={0} red={1}" -f $hitRoot1.ToInt64(), $hRed.ToInt64())
        Check "11.4" "probe-process-named-pwsh" ($r1.hitProcess -eq "pwsh")
        Stop-Kind "c"
        Start-Sleep -Milliseconds 500
        $r2 = Test-TopUnoccluded $hStudio
        Say ("PROBE no-test-occluder: ok={0} reason='{1}' hit={2} hitProcess='{3}' hitTitle='{4}'" -f
            $r2.ok, $r2.reason, $r2.hit.ToInt64(), $r2.hitProcess, $r2.hitTitle)
        # Expectation: ok. If another of the owner's own windows (e.g. the small
        # Blender window over Studio's left panel) is above Studio in z-order,
        # the probe names it - that is not a failure of the probe logic, so
        # "occluded by a non-test window" is accepted and quoted.
        $isTestOccluder = ($r2.reason -eq "occluded") -and ($r2.hitTitle -like "CAPWIN-SMOKE-*")
        Check "11.4" "probe-clear-no-test-occluder" (($r2.ok -eq $true) -or ((-not $r2.ok) -and ($r2.reason -eq "occluded") -and (-not $isTestOccluder))) "result quoted above"
        $rectAfter = New-Object CapWin+RECT
        [void][CapWin]::GetWindowRect($hStudio, [ref]$rectAfter)
        Check "11.4" "studio-rect-unchanged-across-case" ((($rectBefore.Left -eq $rectAfter.Left) -and ($rectBefore.Top -eq $rectAfter.Top) -and ($rectBefore.Right -eq $rectAfter.Right) -and ($rectBefore.Bottom -eq $rectAfter.Bottom)))
            ("before ({0},{1})-({2},{3}) after ({4},{5})-({6},{7})" -f $rectBefore.Left, $rectBefore.Top, $rectBefore.Right, $rectBefore.Bottom, $rectAfter.Left, $rectAfter.Top, $rectAfter.Right, $rectAfter.Bottom)
    }
    $verdicts["11.4"] = Run-Case "11.4" "Test-TopUnoccluded (lib) on Studio: occluder present -> named; absent -> clear" $caseC
    # ---- 11.5 baseline (no test occluder; other app foreground) ---------------
    $caseD = {
        param($attempt)
        Stop-Kind "c"
        $hAppb = Start-TestWindow -Title "CAPWIN-SMOKE-APPB" -Kind "d" -X $appbX -Y $appbY -W 320 -H 200 -TakeForeground
        Start-Sleep -Milliseconds 800
        # best-effort foreground: if the helper's SetForegroundWindow did not take,
        # use the same no-input technique as the tool's legacy rung c
        $fg = [CapWin]::GetForegroundWindow()
        if ($fg -ne $hAppb) {
            [void][CapWin]::AllowSetForegroundWindow([uint32]::MaxValue)
            [void][CapWin]::SwitchToThisWindow($hAppb, $true)
            Start-Sleep -Milliseconds 600
            $fg = [CapWin]::GetForegroundWindow()
        }
        $fgInfo = Get-WindowProcInfo $fg
        Say ("SETUP baseline foreground: handle={0} process='{1}' title='{2}' (our APPB window: {3})" -f
            $fg.ToInt64(), $fgInfo.process, $fgInfo.title, ($fg -eq $hAppb))
        Check "11.5" "other-app-foreground" ($fg -ne $hStudio) ("foreground handle {0} != studio {1}" -f $fg.ToInt64(), $hStudio.ToInt64())
        $c = Invoke-Capture "capwin_smoke_d_baseline"
        Show-CaptureOutput "11.5" $c
        Check "11.5" "exit-code-0" ($c.Code -eq 0)
        Check "11.5" "valid-ok" ($c.Stdout -match "VALID=OK")
        Check "11.5" "no-raise-geometry-changed" ($c.Stdout -notmatch "RAISE-GEOMETRY-CHANGED")
        $rPre = Get-WindowRectLine $c.Stdout "PRE"
        $rPost = Get-WindowRectLine $c.Stdout "POST"
        Check "11.5" "windowrect-pre-post-equal" (Test-RectsEqual $rPre $rPost)
        Check "11.5" "foreground-unchanged" ($c.Stdout -match "VALIDITY FOREGROUND before=(\S+) after=\1 \(equal")
        if ($c.Stdout -match "RAISE hwnd=TOPMOST noactivate HELD") {
            Say "NOTE 11.5: escalation fired (a topmost window sits over part of Studio - e.g. Blender's small window over the left panel, or a toast); TOPMOST was held across the blit only"
            Check "11.5" "notopmost-restored-after-blit" ($c.Stdout -match "RAISE hwnd=NOTOPMOST \(restore after blit, noactivate\) returned=True")
        } else {
            Say "NOTE 11.5: escalation did not fire (the plain raise cleared every occluder, or none existed)"
        }
        Check "11.5" "studio-notopmost-after" (-not (Get-IsTopmost $hStudio))
        Stop-Kind "d"
    }
    $verdicts["11.5"] = Run-Case "11.5" "baseline: no test occluder, other app foreground on primary, default capture" $caseD

    Say ""
    Say "=== SMOKE SUMMARY ==="
    foreach ($k in @("11.1", "11.2", "11.3", "11.4", "11.5")) {
        Say ("SUMMARY {0}: {1}" -f $k, $(if ($verdicts[$k]) { "PASS" } else { "NOT PROVEN" }))
    }
}
finally {
    Stop-AllTestWindows
    try { Remove-Item $script:helperPath -ErrorAction SilentlyContinue } catch { }
    try { Remove-Item (Join-Path $env:TEMP ("capwin_smoke_{0}_*_handle.txt" -f $PID)) -ErrorAction SilentlyContinue } catch { }
    Say "TEARDOWN complete (test windows killed, helper + handle files removed)"
}
Say "SMOKE-DONE (evidence appended to docs\progress\CAPWIN_EVIDENCE_RAW.log as steps 11.1-11.5)"
exit 0