<#
  capture-window.ps1 - capture one application window (Roblox Studio, Blender,
  ...) at native resolution, with a validity gate, no synthetic input, and
  with the window staying on whatever display it already occupies.

  Why: a screen grab of whatever happens to be on top (VS Code, a dialog,
  the wrong monitor) wastes a turn and can mislead the model. This script
    1. finds the window by process name (exact, then prefix) and optional
       title text,
    2. identifies the WORK DISPLAY from tools\capwin.config.json by its
       PROPERTIES (size, primary flag, position above the primary - never by
       monitor number) and refuses a window that is not on it:
       VALID=INVALID(wrong display) with an ACTION line saying where the
       window is. It NEVER moves a window between displays to fix that.
       By default it NEVER normalises (no maximise/restore/move): not-maximised is
       fine - the window rect is captured as it is, still inside the work display.
       A minimised target gets ONE non-activating ShowWindow(SW_SHOWNOACTIVATE)
       attempt; if still iconic the capture is VALID=INVALID(minimised) with an
       ACTION line. -Normalize keeps the old in-place maximise/restore behaviour,
    3. DEFAULT PATH (closeout 5A) - top-of-z-order, NO FOCUS, NO INPUT:
       never calls SetForegroundWindow / AttachThreadInput /
       AllowSetForegroundWindow / SwitchToThisWindow / SystemParametersInfo
       / ShowWindow(SW_MAXIMIZE|SW_RESTORE|SW_SHOW) and sends no synthetic
       input. Instead it RAISES the target to the top of the z-order on its
       monitor WITHOUT activating:
       SetWindowPos(h, HWND_TOP, 0,0,0,0, SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE)
       and gates TOP-PRE (before the blit) and TOP-POST (right after the
       blit): a 7x7 grid + 4 corners inset 8 px + the centre inside the DWM
       visible rect, where WindowFromPoint -> GetAncestor(GA_ROOT) must be
       the target (or its own child) at ALL points, plus DWMWA_CLOAKED==0
       and IsWindowVisible. TOP-PRE retries once after 500 ms; if it still
       fails (e.g. another always-on-top window is over the target) the tool
       re-raises with HWND_TOPMOST (same flags) and HOLDS it across the whole
       TOP-PRE -> settle -> blit -> TOP-POST sequence, restoring
       HWND_NOTOPMOST (same flags) in a finally block AND explicitly before
       any INVALID `exit` that can happen while it is held (PowerShell
       `exit` does not run finally blocks) - so the window is NEVER left
       TOPMOST. RAISE lines are logged. -NoEscalate (TEST-ONLY, used by
       tools\capwin_smoke.ps1) skips the TOPMOST step so a TOP-PRE failure
       surfaces as VALID=INVALID instead; default behaviour unchanged. An
       occluder
       yields VALID=INVALID(occluded by <process> '<title>' handle <h>) with
       an ACTION line and NOTHING is saved (an occluded frame is never
       evidence); the tool never moves or closes the occluder.
       FOREGROUND-BEFORE / FOREGROUND-AFTER handles are printed and must be
       equal (focus untouched). KNOWN LIMIT: click-through/transparent
       overlays (toasts, Game Bar) are invisible to WindowFromPoint - the
       vision loop is the backstop.
       The OLD FOCUS LADDER survives BEHIND AN EXPLICIT -RequireFocus switch
       (-TestRung implies it) for legacy recipes - up to 3 rounds,
       each round trying in order: (a) AttachThreadInput +
       SetForegroundWindow, (b) foreground-lock timeout 0 via
       SystemParametersInfo with fWinIni=0 (NO persistence, restored in a
       finally block with a printed read-back) - OPT-IN, NOT PROVEN: this
       rung mutates a GLOBAL OS setting (SPI_SETFOREGROUNDLOCKTIMEOUT) and
       has poisoned this machine once, so it runs ONLY with -AllowSpiRung
       (default ladder = a, then c), (c)
       AllowSetForegroundWindow(ASFW_ANY) + SwitchToThisWindow -
       NO synthetic keystrokes, no ShowWindow(SW_SHOW), no window moves -
       and verifies the foreground BEFORE (FG-PRE, winning rung logged as
       FOCUSRUNG) and AFTER (FG-POST) the capture. Legacy mode only; the
       default path prints TOP-PRE / TOP-POST / FOREGROUND lines instead,
    4. captures only that window (or a crop inside it) at native pixels -
       per-monitor DPI aware, so a 1440p window is 2560x1440, not a
       scaled-down copy,
    5. prints machine-readable validity lines (each check its own line) and
       a CAPTURE stats line (luminance, distinct colours, FNV-1a hash of a
       64x64 downscale),
    6. VALID=OK saves the normal name; VALID=INVALID(<reason>) saves
       <name>_INVALID.<ext> and says so, then exits 1.

  Usage (Windows PowerShell 5.1 or pwsh 7):
    .\capture-window.ps1 -Process RobloxStudio
    .\capture-window.ps1 -Process RobloxStudio -Evidence -Out docs\progress\shots\
    .\capture-window.ps1 -Process RobloxStudio -Evidence -Out shots\victory.png
    .\capture-window.ps1 -Process RobloxStudio -Title "place_master_restore3" -Out shots\p.jpg
    .\capture-window.ps1 -Process blender -Out shots\ -Name blend-front
    .\capture-window.ps1 -Process RobloxStudio -Crop 1600,200,800,600 -Out shots\panel.jpg
    .\capture-window.ps1 -Process RobloxStudio -Monitor 1     # phantom-stranded windows only: relocation target
    .\capture-window.ps1 -Process RobloxStudio -Config tools\capwin.config.json   # work-display config override
    .\capture-window.ps1 -ValidateOnly shots\bad.png -ExpectedW 2578 -ExpectedH 1398
    .\capture-window.ps1 -Process notepad -RequireFocus -TestRung c -NoNormalize      # legacy focus path: rung c end to end
   .\capture-window.ps1 -Process notepad -RequireFocus -TestRung b -AllowSpiRung      # NOT PROVEN, opt-in global-state mutation

  Formats:
    default      JPG q90, size-limited by -MaxKB (default 350 KB): the quality
                 is lowered by 5 down to 60, then the image is downscaled in
                 10% steps (min long edge 1200 px) until it fits. A model counts
                 image bytes in context, so the cap keeps quick looks cheap.
    -Evidence    lossless PNG (the validity layer is computed on these
                 pixels) PLUS a size-limited view copy <name>.view.jpg (same
                 cap logic). OPEN the view copy; commit/cite the PNG.
                 Anything cited in an evidence log or committed MUST be a
                 PNG captured with -Evidence.

  Where the image goes (-Out is optional; the caller decides):
    no -Out                 .\screenshots\<name>-<timestamp>.<ext>
    -Out a folder\          <folder>\<name>-<timestamp>.<ext>
    -Out a\file.png         exactly that file (overwritten); the extension
                            follows the effective format (.png for -Evidence)
    <name> is -Name if given, else the process name. Folders are created as
    needed. A "Saved: <full path>" line is printed for every file written.

  -Crop x,y,width,height is relative to the window's top-left corner.

  Validity layer (each check prints its own raw line; VALID=OK only when all
  PASS):
    DEFAULT PATH (closeout 5A, no focus):
      TOP-PRE/TOP-POST the window is the top-most unobscured one on its
                    monitor (occlusion grid) before AND after the blit
      FOREGROUND      before == after (the capture never took focus)
      WINDOWRECT      PRE == POST (the window was never moved)
    LEGACY PATH (-RequireFocus / -TestRung):
      FG-PRE/FG-POST  the window is the foreground window before AND after
                    the blit (an occluder that appears mid-capture = INVALID)
    V1              DWM visible-rect size vs window-rect size: the two APIs
                    agree within the invisible border delta for a healthy
                    window and disagree by hundreds of px for a phantom-
                    stranded one (the phantom-monitor bug)
    V2              window rect fully inside a PHYSICAL monitor (phantom
                    monitors inside the virtual screen are rejected)
    V3              < 2 flat edge bands (a mis-framed blit grabs flat
                    off-screen/transparent strips)
    TOP/LEFT/CENTER Studio profile only: the frame has real Studio chrome
                    (a flat top strip or a light low-diversity panel over
                    the centre is an OS dialog, not Studio)
    NOTBLACK        Generic profile only: the capture is not all-black
  Profile Auto = Studio for RobloxStudio* processes, Generic otherwise
  (Blender, ...).

  Display rule: the work display is identified by PROPERTIES from
  capwin.config.json (size, primary flag, above-primary position) - monitor
  numbering is not a stable handle and is never used. A window sitting on
  any OTHER real monitor is INVALID(wrong display) with an ACTION line
  saying where it is; the tool never moves a window to fix that. Normalise
  is OFF by default (closeout 5A): no maximise/restore/move - a
  not-maximised window is captured as it is; pass -Normalize for the old
  in-place behaviour. With -Normalize, only a window stranded on a phantom
  monitor (centre on no physical monitor) is moved: to the work display
  when the config identifies one, else to the single non-primary monitor
  when exactly one exists, else to the monitor given by -Monitor, else
  INVALID with an ACTION block. The primary monitor is never a relocation
  target unless it is the only monitor.
#>
param(
    [string]$Process = "",
    [string]$Out = "",
    [string]$Name = "",
    [string]$Title = "",
    [int[]]$Crop = @(),
    [int]$SettleMs = 400,
    [ValidateSet("jpg","png")] [string]$Format = "jpg",
    [ValidateRange(50,100)] [int]$Quality = 90,
    [int]$MaxKB = 350,
    [switch]$Evidence,
    [ValidateSet("Auto","Studio","Generic")] [string]$Profile = "Auto",
    [switch]$NoNormalize,   # LEGACY (with -RequireFocus): skip the in-place maximise/restore
    [int]$Monitor = -1,
    [switch]$NoForeground,  # LEGACY (with -RequireFocus): skip the activation attempt, verify only; in the default no-focus path it is a no-op (focus is NEVER taken) - kept so old recipes keep parsing
    [switch]$Normalize,     # default path: keep the old in-place maximise/restore behaviour (off by default - not-maximised is fine)
    [switch]$RequireFocus,  # LEGACY: the old focus ladder (rung b only with -AllowSpiRung, NOT PROVEN). Default = no focus, top-of-z-order
    [string]$Config = "",
    [string]$ValidateOnly = "",
    [int]$ExpectedW = 0,
    [int]$ExpectedH = 0,
    [ValidateSet("b","c")] [string]$TestRung = "",  # implies -RequireFocus
    [switch]$AllowSpiRung,
    [switch]$NoEscalate   # TEST-ONLY (tools\capwin_smoke.ps1): skip the HWND_TOPMOST escalation step; a TOP-PRE failure then surfaces as VALID=INVALID instead. Default behaviour is unchanged without it.
)
$ErrorActionPreference = "Stop"

# Win32 P/Invoke + measurement helpers live in capwin-lib.ps1 (same folder).
$libPath = Join-Path $PSScriptRoot 'capwin-lib.ps1'
if (-not (Test-Path -LiteralPath $libPath)) { throw "capwin-lib.ps1 not found next to capture-window.ps1: $libPath" }
. $libPath
# ---- -ValidateOnly: re-check an existing file ---------------------------------
# Runs the size (V1) + edge-band (V3) + profile checks against a PNG/JPG
# already on disk (no window involved, so no FG/V2). Used to prove the
# checker FAILs on known-bad phantom-monitor captures.
if ($ValidateOnly) {
    if (-not (Test-Path -LiteralPath $ValidateOnly)) { throw "-ValidateOnly file not found: $ValidateOnly" }
    $vProfile = $Profile
    if ($vProfile -eq "Auto") { $vProfile = "Studio" }
    $imgPath = (Resolve-Path -LiteralPath $ValidateOnly).Path
    $img = [System.Drawing.Image]::FromFile($imgPath)
    $v = $null
    try {
        $v = New-Object System.Drawing.Bitmap($img)
        Write-Host ("VALIDATE {0} {1}x{2} (profile {3})" -f $ValidateOnly, $img.Width, $img.Height, $vProfile)
        $sizeOk = ($ExpectedW -le 0) -and ($ExpectedH -le 0)
        if (-not $sizeOk) {
            $sizeOk = ($img.Width -eq $ExpectedW) -and ($img.Height -eq $ExpectedH)
            Write-Host ("VALIDATE V1 size {0}x{1} vs expected {2}x{3} {4}" -f $img.Width, $img.Height, $ExpectedW, $ExpectedH, $(if ($sizeOk) { "PASS" } else { "FAIL" }))
        } else {
            Write-Host "VALIDATE V1 size (no expected size given) PASS"
        }
        $edge = Test-EdgeBands -Bmp $v
        Write-Host ("VALIDATE V3 edgeBands flatCount={0} {1}" -f $edge.FlatBands, $(if ($edge.Ok) { "PASS" } else { "FAIL" }))
        $stats = Get-CaptureStats -Bmp $v -LitThreshold 24
        $hash = Get-Fnv1aHash -Bmp $v
        $allOk = $sizeOk -and $edge.Ok
        if ($vProfile -eq "Studio") {
            $regions = Test-RegionStats -Bmp $v
            $topOk = $regions.Top.Distinct -ge 16
            $leftOk = $regions.Left.Distinct -ge 8
            $centerOk = -not (($regions.Center.MeanLum -gt 90) -and ($regions.Center.Distinct -lt 400))
            Write-Host ("VALIDATE TOP top24px distinctColors={0} meanLum={1} (>=16, chrome) {2}" -f $regions.Top.Distinct, $regions.Top.MeanLum, $(if ($topOk) { "PASS" } else { "FAIL" }))
            Write-Host ("VALIDATE LEFT left24px distinctColors={0} meanLum={1} (>=8) {2}" -f $regions.Left.Distinct, $regions.Left.MeanLum, $(if ($leftOk) { "PASS" } else { "FAIL" }))
            Write-Host ("VALIDATE CENTER centre60pct distinctColors={0} meanLum={1} (not light-panel) {2}" -f $regions.Center.Distinct, $regions.Center.MeanLum, $(if ($centerOk) { "PASS" } else { "FAIL" }))
            $allOk = $allOk -and $topOk -and $leftOk -and $centerOk
        } else {
            $notBlack = $stats.MeanLum -gt 5
            Write-Host ("VALIDATE NOTBLACK meanLum={0} (>5) {1}" -f $stats.MeanLum, $(if ($notBlack) { "PASS" } else { "FAIL" }))
            $allOk = $allOk -and $notBlack
        }
        $vExt = [System.IO.Path]::GetExtension($ValidateOnly)
        $vFmt = if ($vExt -eq ".png") { "png" } else { "jpg" }
        Write-Host ("CAPTURE {0} {1}x{2} meanLum={3} litFraction={4} distinctColors={5} minLum={6} maxLum={7} format={8} fileBytes={9} hash={10}" -f
            $ValidateOnly, $stats.Width, $stats.Height, $stats.MeanLum, $stats.LitFraction, $stats.DistinctColors, $stats.MinLum, $stats.MaxLum, $vFmt, (Get-Item -LiteralPath $ValidateOnly).Length, $hash)
        if ($allOk) {
            Write-Host "VALID=OK"
            exit 0
        }
        Write-Host ("VALID=INVALID(validate sizeOk={0} edgeOk={1} profile={2})" -f $sizeOk, $edge.Ok, $vProfile)
        exit 1
    } finally {
        if ($v) { $v.Dispose() }
        $img.Dispose()
    }
}
# ---- resolve output path FIRST, so a bad path fails before anything moves ----
$mainExt = if ($Evidence) { ".png" } else { ".$Format" }
$stamp = Get-Date -Format "yyyyMMdd-HHmmss-fff"
$base = (($(if ($Name) { $Name } else { $Process })) -replace '[^\w.-]+', '_')
$file = "$base-$stamp$mainExt"
if (-not $Out) {
    $Out = Join-Path "screenshots" $file
} elseif ($Out -match '[\\/]$' -or (Test-Path -LiteralPath $Out -PathType Container) -or
          -not [System.IO.Path]::GetExtension($Out)) {
    $Out = Join-Path $Out $file
} elseif ([System.IO.Path]::GetExtension($Out) -ne $mainExt) {
    $Out = [System.IO.Path]::ChangeExtension($Out, $mainExt)
}
# Relative paths are relative to the current PowerShell location (the
# project folder when a session runs it), not the process working directory.
$Out = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Out)

if (-not $Process) { throw "-Process is required for a capture (or use -ValidateOnly <file>)." }

# Exact name first, then a prefix match: Roblox Studio has run as both
# RobloxStudioBeta.exe and RobloxStudio.exe, so -Process RobloxStudio finds
# either. Processes without a window (e.g. RobloxCrashHandler) are skipped.
$procs = @(Get-Process -Name $Process -ErrorAction SilentlyContinue |
    Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero })
if (-not $procs) {
    $procs = @(Get-Process -Name "$Process*" -ErrorAction SilentlyContinue |
        Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero })
}
if ($Title) { $procs = @($procs | Where-Object { $_.MainWindowTitle -like "*$Title*" }) }
$p = $procs | Select-Object -First 1
if (-not $p) { throw "No visible window for process '$Process'$(if ($Title) { " with title '*$Title*'"})." }
$h = $p.MainWindowHandle

$profileName = $Profile
if ($profileName -eq "Auto") {
    if ($p.Name -like "RobloxStudio*") { $profileName = "Studio" } else { $profileName = "Generic" }
}
Write-Host ("WINDOW '{0}' (process {1}, handle {2}, profile {3})" -f $p.MainWindowTitle, $p.Name, $h, $profileName)

# ---- display rule -----------------------------------------------------------
# The primary display belongs to the human; this window lives on whatever
# work display the user put it on. Find the monitor it is on and stay there.
$mons = Get-Monitors
for ($i = 0; $i -lt $mons.Count; $i++) {
    $m = $mons[$i]
    Write-Host ("MONITOR {0} L={1} T={2} R={3} B={4} ({5}x{6}) dpi={7} primary={8}" -f
        $i, $m.rc.Left, $m.rc.Top, $m.rc.Right, $m.rc.Bottom, ($m.rc.Right - $m.rc.Left), ($m.rc.Bottom - $m.rc.Top), $m.dpi,
        $(if ($m.primary) { "yes" } else { "no" }))
}
# ---- work display (config, not index) ---------------------------------------
# capwin.config.json identifies the work display by PROPERTIES (size, primary
# flag, position above the primary) - monitor numbering and script indexes
# change between boots ("display 4" in Windows settings is index 3 today).
# A window not on it is INVALID(wrong display) with an ACTION line; the tool
# never moves a window to fix that.
$cfgPath = $Config
if (-not $cfgPath) { $cfgPath = Join-Path $PSScriptRoot 'capwin.config.json' }
$workIdx = -1
$workCfg = $null
$workCfgLoaded = $false
if (-not (Test-Path -LiteralPath $cfgPath)) {
    Write-Host ("WORKDISPLAY NOT-LOADED (config not found: {0})" -f $cfgPath)
} else {
    try {
        $workCfg = (Get-Content -LiteralPath $cfgPath -Raw | ConvertFrom-Json).workDisplay
        $workCfgLoaded = $true
    } catch {
        Write-Host ("WORKDISPLAY NOT-LOADED (config unreadable: {0})" -f $_.Exception.Message)
    }
}
if ($workCfgLoaded) {
    $found = Find-WorkDisplayIndex $mons $workCfg
    $workIdx = $found.Index
    if ($workIdx -ge 0) {
        $wm = $mons[$workIdx]
        Write-Host ("WORKDISPLAY index={0} L={1} T={2} R={3} B={4} ({5}x{6}) dpi={7} primary={8} (config {9})" -f
            $workIdx, $wm.rc.Left, $wm.rc.Top, $wm.rc.Right, $wm.rc.Bottom,
            ($wm.rc.Right - $wm.rc.Left), ($wm.rc.Bottom - $wm.rc.Top), $wm.dpi,
            $(if ($wm.primary) { "yes" } else { "no" }), $cfgPath)
    } else {
        Write-Host ("WORKDISPLAY NOT-FOUND (no monitor matches {0}x{1} primary={2} abovePrimary={3}; {4} size-candidate(s) checked; config {5})" -f
            $workCfg.width, $workCfg.height, $workCfg.primary, $workCfg.abovePrimary, $found.Candidates, $cfgPath)
    }
}
# A minimised window has no usable rect (Windows parks it at -32000,-32000),
# so its monitor cannot be read from the rect. Restore it FIRST, before the
# first measurement below, so the monitor logic reads the real placement: the
# window must stay on the monitor the user put it on, and SW_RESTORE returns
# it to exactly that monitor. (This also runs before the phantom-monitor
# decision, which would otherwise mis-read a minimised rect as "off-screen".)
if ([CapWin]::IsIconic($h)) {
    [void][CapWin]::ShowWindow($h, 9)   # SW_RESTORE (minimised only)
    Start-Sleep -Milliseconds 1000
}
$state = Measure-WindowState $h $mons
# Which monitor owns this window? Centre-in-bounds first, then
# MonitorFromWindow(NEAREST) with the same confirm (the two can disagree for
# a window straddling the virtual-screen seam).
$cx = ($state.Rect.Left + $state.Rect.Right) / 2
$cy = ($state.Rect.Top + $state.Rect.Bottom) / 2
$monIndex = -1
for ($i = 0; $i -lt $mons.Count; $i++) {
    $m = $mons[$i]
    if (($cx -ge $m.rc.Left) -and ($cx -lt $m.rc.Right) -and ($cy -ge $m.rc.Top) -and ($cy -lt $m.rc.Bottom)) { $monIndex = $i; break }
}
if ($monIndex -lt 0) {
    $hMon = [CapWin]::MonitorFromWindow($h, 2)   # MONITOR_DEFAULTTONEAREST
    for ($i = 0; $i -lt $mons.Count; $i++) {
        if ($mons[$i].h -eq $hMon) {
            $m = $mons[$i]
            if (($cx -ge $m.rc.Left) -and ($cx -lt $m.rc.Right) -and ($cy -ge $m.rc.Top) -and ($cy -lt $m.rc.Bottom)) { $monIndex = $i }
            break
        }
    }
}
if ($monIndex -lt 0) {
    Write-Host ("WINDOWMONITOR index=-1 (window centre {0},{1} not inside any physical monitor - phantom)" -f [int]$cx, [int]$cy)
} else {
    Write-Host ("WINDOWMONITOR index={0} (window centre {1},{2} inside its bounds)" -f $monIndex, [int]$cx, [int]$cy)
}

Write-Host ("WINDOWRECT PRE L={0} T={1} R={2} B={3} ({4}x{5}) maximized={6} inVirtualScreen={7} insideMonitor={8}" -f
    $state.Rect.Left, $state.Rect.Top, $state.Rect.Right, $state.Rect.Bottom, $state.Width, $state.Height, [CapWin]::IsZoomed($h), $state.OnVirtualScreen, $state.InsideMonitor)

# ---- wrong-display gate (never fixed by moving the window) -------------------
# A window on a real monitor that is NOT the config's work display is
# invalid: the frame would be of the wrong physical screen, and moving the
# window between displays is the user's job, not the tool's. Aborts BEFORE
# normalise, so WINDOWRECT PRE is also the final rect (no move ever happens).
if ($monIndex -ge 0) {
    if (-not $workCfgLoaded) {
        $m0 = $mons[$monIndex]
        Write-Host "VALIDITY WORKDISPLAY work display NOT IDENTIFIED (config missing or unreadable) FAIL"
        Write-Host "VALID=INVALID(config-missing) (nothing saved: aborted before normalise; window NOT moved)"
        Write-Host ("ACTION: window '{0}' is on monitor index {1} L={2} T={3} R={4} B={5} ({6}x{7}). Recreate tools\capwin.config.json (workDisplay: width/height/primary/abovePrimary) and re-run." -f
            $p.MainWindowTitle, $monIndex, $m0.rc.Left, $m0.rc.Top, $m0.rc.Right, $m0.rc.Bottom,
            ($m0.rc.Right - $m0.rc.Left), ($m0.rc.Bottom - $m0.rc.Top))
        exit 1
    }
    if ($workIdx -lt 0) {
        $m0 = $mons[$monIndex]
        Write-Host ("VALIDITY WORKDISPLAY window on monitor index={0}, work display NOT-FOUND in config FAIL" -f $monIndex)
        Write-Host "VALID=INVALID(wrong display) (nothing saved: aborted before normalise; window NOT moved)"
        Write-Host ("ACTION: window '{0}' is on monitor index {1} L={2} T={3} R={4} B={5} ({6}x{7}), but NO monitor matches the work-display config ({8}x{9} primary={10} abovePrimary={11}) - the config or the display setup is wrong. Fix one, then re-run." -f
            $p.MainWindowTitle, $monIndex, $m0.rc.Left, $m0.rc.Top, $m0.rc.Right, $m0.rc.Bottom,
            ($m0.rc.Right - $m0.rc.Left), ($m0.rc.Bottom - $m0.rc.Top),
            $workCfg.width, $workCfg.height, $workCfg.primary, $workCfg.abovePrimary)
        exit 1
    }
    if ($monIndex -ne $workIdx) {
        $m0 = $mons[$monIndex]
        $mw = $mons[$workIdx]
        Write-Host ("VALIDITY WORKDISPLAY window on monitor index={0}, work display index={1} FAIL" -f $monIndex, $workIdx)
        Write-Host "VALID=INVALID(wrong display) (nothing saved: aborted before normalise; window NOT moved)"
        Write-Host ("ACTION: window '{0}' is on monitor index {1} L={2} T={3} R={4} B={5} ({6}x{7}) primary={8}; the work display is index {9} L={10} T={11} R={12} B={13} ({14}x{15}). Move the window to the work display (drag it, or Win+Shift+Arrow) and re-run - this tool never moves a window between displays." -f
            $p.MainWindowTitle, $monIndex, $m0.rc.Left, $m0.rc.Top, $m0.rc.Right, $m0.rc.Bottom,
            ($m0.rc.Right - $m0.rc.Left), ($m0.rc.Bottom - $m0.rc.Top), $(if ($m0.primary) { "yes" } else { "no" }),
            $workIdx, $mw.rc.Left, $mw.rc.Top, $mw.rc.Right, $mw.rc.Bottom,
            ($mw.rc.Right - $mw.rc.Left), ($mw.rc.Bottom - $mw.rc.Top))
        exit 1
    }
    Write-Host ("VALIDITY WORKDISPLAY window on monitor index={0}, work display index={1} PASS" -f $monIndex, $workIdx)
}

# ---- normalise (LEGACY behaviour, closeout 5A) --------------------------------
# Normalising is OFF by default: no maximise, no restore, no move (a
# not-maximised window is captured as it is, still inside the work display).
# The old in-place behaviour (incl. the phantom-monitor relocation rule) runs
# when -Normalize is passed in the default path, or in legacy -RequireFocus
# mode unless -NoNormalize is passed.
$modeFocus = [bool]$RequireFocus -or (-not [string]::IsNullOrWhiteSpace($TestRung))
$doNormalize = if ($modeFocus) { (-not $NoNormalize) -or $Normalize } else { $Normalize }
if ($doNormalize) {
    # Normalise IN PLACE on the window's own monitor: restore if minimised,
    # maximise in place. The ONLY cross-monitor move left is a
    # phantom-stranded window (centre on NO physical monitor): to the work
    # display when the config identifies one, else the single non-primary
    # monitor, else -Monitor, else INVALID. -Monitor no longer re-homes a
    # window that already sits on a real monitor,
    # and the primary is never a relocation target unless it is the only
    # monitor (the pre-amendment phantom rule, kept).
    $target = $monIndex
    $moved = $false
    if ($monIndex -lt 0) {
        if ($workIdx -ge 0) {
            $target = $workIdx
        } elseif ($Monitor -ge 0) {
            if ($Monitor -ge $mons.Count) { throw "-Monitor $Monitor out of range (0..$($mons.Count - 1))." }
            $target = $Monitor
        } else {
            $nonPrimary = @()
            for ($i = 0; $i -lt $mons.Count; $i++) { if (-not $mons[$i].primary) { $nonPrimary += $i } }
            if ($nonPrimary.Count -eq 1) {
                $target = $nonPrimary[0]
            } elseif ($mons.Count -eq 1) {
                $target = 0
            } else {
                Write-Host "VALID=INVALID(window on phantom monitor) (nothing saved; window NOT moved)"
                Write-Host "ACTION: the window rect is on NO physical monitor and there is no single non-primary monitor to move it to."
                Write-Host "ACTION: reconnect the expected display, or re-run with -Monitor <index> using the MONITOR line indices above."
                exit 1
            }
        }
        if ($mons[$target].primary -and $mons.Count -gt 1) {
            Write-Host "VALID=INVALID(window on phantom monitor) (nothing saved; window NOT moved)"
            Write-Host ("ACTION: the relocation target (index {0}) is the primary display; the tool never moves a window onto the primary when other monitors exist. Move the window yourself, or re-run with -Monitor <non-primary index>." -f $target)
            exit 1
        }
    }
    $t = $mons[$target]
    if (($state.Rect.Left -lt ($t.rc.Left - 9)) -or ($state.Rect.Top -lt ($t.rc.Top - 9)) -or ($state.Rect.Right -gt ($t.rc.Right + 9)) -or ($state.Rect.Bottom -gt ($t.rc.Bottom + 9))) {
        # Window (fully or partly) off its target monitor: move it onto that
        # monitor's work area, then let the maximise below fill it.
        [void][CapWin]::MoveWindow($h, $t.work.Left, $t.work.Top, ($t.work.Right - $t.work.Left), ($t.work.Bottom - $t.work.Top), $true)
        $moved = $true
        Start-Sleep -Milliseconds 1000
    }
    if ([CapWin]::IsIconic($h)) {
        [void][CapWin]::ShowWindow($h, 9)   # SW_RESTORE (minimised only)
        Start-Sleep -Milliseconds 700
    }
    if (-not [CapWin]::IsZoomed($h)) {
        [void][CapWin]::ShowWindow($h, 3)   # SW_MAXIMIZE in place (current monitor)
        Start-Sleep -Milliseconds 1000
    } elseif (-not $moved) {
        Start-Sleep -Milliseconds 300
    }
    $state = Measure-WindowState $h $mons
}

if ($doNormalize) {
    Write-Host ("WINDOWRECT POST L={0} T={1} R={2} B={3} ({4}x{5}) maximized={6} inVirtualScreen={7} insideMonitor={8}" -f
        $state.Rect.Left, $state.Rect.Top, $state.Rect.Right, $state.Rect.Bottom, $state.Width, $state.Height, [CapWin]::IsZoomed($h), $state.OnVirtualScreen, $state.InsideMonitor)
}
# ---- top-of-z-order gate (closeout 5A) ----------------------------------------
# DEFAULT PATH: no activation, no input. The target is RAISED to the top of the
# z-order on its monitor (SetWindowPos HWND_TOP, SWP_NOACTIVATE) and gated
# TOP-PRE (before the blit) and TOP-POST (right after) on being the top-most
# UNOBSCURED window there: 7x7 grid + 4 corners inset 8 px + the centre inside
# the DWM visible rect; WindowFromPoint -> GetAncestor(GA_ROOT) must be the
# target root at ALL points, plus DWMWA_CLOAKED==0 and IsWindowVisible.
# TOP-PRE retries once after 500 ms, then escalates to HWND_TOPMOST (held
# across the blit and restored in the finally block below, even on error - the
# window is NEVER left TOPMOST). An occluder is NAMED and NOTHING is saved.
# KNOWN LIMIT: click-through/transparent overlays (toasts, Game Bar) are
# invisible to WindowFromPoint - the vision loop is the backstop for those.
# Get-WindowProcInfo / Test-TopUnoccluded / TopFailReason live in
# capwin-lib.ps1 (dot-sourced above) - moved there in closeout 5A so
# tools\capwin_smoke.ps1 can probe a live window without running a capture.
$topPreOk = $false
$topPostOk = $false
$fgEqual = $false
$topmostHeld = $false
$swpNoActivate = [uint32]0x0013   # SWP_NOSIZE (0x1) | SWP_NOMOVE (0x2) | SWP_NOACTIVATE (0x10). Was 0x0012 (NOSIZE missing) -> SetWindowPos(cx=0,cy=0) shrank Studio to its minimum size (818x697)
# ---- hard geometry guard (correction) ----------------
# EVERY SetWindowPos in this script goes through Invoke-GuardedSwp: the window
# rect is read immediately before and after the call and must be IDENTICAL.
# (A missing SWP_NOSIZE asked Windows to resize the target to 0x0, clamped to
# its minimum.) On ANY
# change: name both rects, restore NOTOPMOST if held, save nothing, exit 1.
# The window is NEVER moved back - a second write to a window this tool does
# not own.
function Invoke-GuardedSwp([IntPtr]$H, [IntPtr]$InsertAfter, [uint32]$Flags, [string]$Tag) {
    $rb = New-Object CapWin+RECT
    [void][CapWin]::GetWindowRect($H, [ref]$rb)
    $ok = [CapWin]::SetWindowPos($H, $InsertAfter, 0, 0, 0, 0, $Flags)
    $ra = New-Object CapWin+RECT
    [void][CapWin]::GetWindowRect($H, [ref]$ra)
    if (($rb.Left -ne $ra.Left) -or ($rb.Top -ne $ra.Top) -or ($rb.Right -ne $ra.Right) -or ($rb.Bottom -ne $ra.Bottom)) {
        Write-Host ("RAISE-GEOMETRY-CHANGED {0}: before L={1} T={2} R={3} B={4} ({5}x{6}) -> after L={7} T={8} R={9} B={10} ({11}x{12})" -f
            $Tag, $rb.Left, $rb.Top, $rb.Right, $rb.Bottom, ($rb.Right - $rb.Left), ($rb.Bottom - $rb.Top),
            $ra.Left, $ra.Top, $ra.Right, $ra.Bottom, ($ra.Right - $ra.Left), ($ra.Bottom - $ra.Top))
        if ($script:topmostHeld) {
            $okR = [CapWin]::SetWindowPos($H, [IntPtr]::new(-2), 0, 0, 0, 0, $swpNoActivate)
            Write-Host ("RAISE hwnd=NOTOPMOST (geometry-guard restore, noactivate) returned={0}" -f $okR)
            $script:topmostHeld = $false
        }
        Write-Host "VALID=INVALID(window geometry changed by raise) (nothing saved)"
        Write-Host "ACTION: the tool's own raise changed the target's window rect - do NOT re-run against the live window; report the two rects above. Only the owner can restore the window's placement."
        exit 1
    }
    return $ok
}
try {
    if (-not $modeFocus) {
        # Foreground bookkeeping: the capture must leave it UNTOUCHED.
        $fgBefore = [CapWin]::GetForegroundWindow()
        $fgBeforePid = [uint32]0
        [void][CapWin]::GetWindowThreadProcessId($fgBefore, [ref]$fgBeforePid)
        $fgBeforeProc = "unknown"
        # Parenthesised cast: in argument mode "-Id [int]$fgBeforePid" passes
        # the literal string "[int]1234" and the name comes back "unknown".
        try { $fgBeforeProc = (Get-Process -Id ([int]$fgBeforePid) -ErrorAction Stop).Name } catch { }
        Write-Host ("FOREGROUND-BEFORE handle={0} pid={1} process={2} (the capture will not touch it)" -f $fgBefore.ToInt64(), $fgBeforePid, $fgBeforeProc)
        # Minimised: ONE non-activating restore attempt; still iconic = INVALID.
        if ([CapWin]::IsIconic($h)) {
            $okShow = [CapWin]::ShowWindow($h, 5)   # SW_SHOWNOACTIVATE
            Write-Host ("MINIMISED ShowWindow SW_SHOWNOACTIVATE returned={0}" -f $okShow)
            Start-Sleep -Milliseconds 400
            if ([CapWin]::IsIconic($h)) {
                Write-Host "VALID=INVALID(minimised) (nothing saved)"
                Write-Host "ACTION: the target window is still minimised - restore it (only the owner can click its taskbar button if the non-activating restore did not take) and re-run."
                exit 1
            }
        }
        # Raise to the top of the z-order WITHOUT activating (no focus, no input).
        # GuardedSwp enforces the rect being identical before/after (11.11).
        $okRaise = Invoke-GuardedSwp $h ([IntPtr]::Zero) $swpNoActivate "hwnd=TOP"
        Write-Host ("RAISE hwnd=TOP noactivate returned={0}" -f $okRaise)
        $topPre = Test-TopUnoccluded $h
        if (-not $topPre.ok) {
            Write-Host ("VALIDITY TOP-PRE FAIL (point {0},{1}: {2}) - retrying after 500 ms" -f $topPre.x, $topPre.y, (TopFailReason $topPre))
            Start-Sleep -Milliseconds 500
            $topPre = Test-TopUnoccluded $h
        }
        if (-not $topPre.ok) {
            if ($NoEscalate) {
                Write-Host "ESCALATION SKIPPED (-NoEscalate, test-only): TOP-PRE still failing after the plain raise"
            } else {
                # Escalate: hold the target TOPMOST across the whole sequence.
                # $topmostHeld is set BEFORE the guarded call: from the moment
                # SetWindowPos returns the window IS topmost, so the guard's
                # own geometry-change exit must be able to restore it.
                $topmostHeld = $true
                $okTop = Invoke-GuardedSwp $h ([IntPtr]::new(-1)) $swpNoActivate "hwnd=TOPMOST"
                Write-Host ("RAISE hwnd=TOPMOST noactivate HELD returned={0}" -f $okTop)
                Start-Sleep -Milliseconds 250
                $topPre = Test-TopUnoccluded $h
            }
        }
        $topPreOk = $topPre.ok
        if ($topPreOk) {
            Write-Host ("VALIDITY TOP-PRE points={0} occluded=0 cloaked=0 visible=1 PASS" -f $topPre.points)
        } else {
            Write-Host ("VALIDITY TOP-PRE FAIL (point {0},{1}: {2})" -f $topPre.x, $topPre.y, (TopFailReason $topPre))
            Write-Host ("VALID=INVALID({0}) (nothing saved: an occluded frame is never evidence)" -f (TopFailReason $topPre))
            if ($topPre.reason -eq "occluded") {
                if ($NoEscalate) {
                    Write-Host ("ACTION: '{0}' (process {1}, handle {2}) sits over the target and escalation was disabled (-NoEscalate, test-only). Re-run without -NoEscalate (TOPMOST beats an ordinary occluder) or close/move the occluder. The tool never moves or closes occluders." -f $topPre.hitTitle, $topPre.hitProcess, $topPre.hit.ToInt64())
                } else {
                    Write-Host ("ACTION: '{0}' (process {1}, handle {2}) sits over the target and TOPMOST could not clear it (an always-on-top window above ours, or a click-through overlay such as a toast/Game Bar). Ask the owner to close or move it - only the owner can dismiss a modal that is theirs alone. The tool never moves or closes occluders." -f $topPre.hitTitle, $topPre.hitProcess, $topPre.hit.ToInt64())
                }
            } else {
                Write-Host "ACTION: the target window is not visibly paintable (minimise/ghost/remote-desktop state) - restore it to the work display and re-run."
            }
            # PowerShell `exit` does NOT run finally blocks: restore TOPMOST
            # explicitly before this exit (the finally below is the backstop
            # for terminating errors, not for exit).
            if ($topmostHeld) {
                $okRestore = Invoke-GuardedSwp $h ([IntPtr]::new(-2)) $swpNoActivate "hwnd=NOTOPMOST (explicit restore before INVALID exit)"
                Write-Host ("RAISE hwnd=NOTOPMOST (explicit restore before INVALID exit, noactivate) returned={0}" -f $okRestore)
                $topmostHeld = $false
            }
            # Emit WINDOWRECT POST on this early exit too, so the smoke can
            # hard-check PRE == POST even when the gate rejects (11.3).
            $statePost = Measure-WindowState $h $mons
            Write-Host ("WINDOWRECT POST L={0} T={1} R={2} B={3} ({4}x{5}) maximized={6} inVirtualScreen={7} insideMonitor={8}" -f
                $statePost.Rect.Left, $statePost.Rect.Top, $statePost.Rect.Right, $statePost.Rect.Bottom, $statePost.Width, $statePost.Height, [CapWin]::IsZoomed($h), $statePost.OnVirtualScreen, $statePost.InsideMonitor)
            exit 1
        }
    }
# ---- foreground gate (focus ladder; LEGACY, -RequireFocus / -TestRung) -------
# Up to 3 ROUNDS; each round tries the rungs IN ORDER, re-checking the
# foreground after each rung (settle >= 600 ms):
#   a. AttachThreadInput + SetForegroundWindow (the classic path)
#   b. foreground-lock timeout -> 0 via SystemParametersInfo, fWinIni=0
#      (NO persistence). OPT-IN, NOT PROVEN (2C): this rung
#      mutates a GLOBAL OS setting and has poisoned this machine once
#      (1B-era GET/SET mix-up, CAPWIN log 9.6-9.8); it runs ONLY when
#      -AllowSpiRung is passed - the default ladder is rung a, then rung c.
#      No passing proof exists: the 205 s idle proof and the sentinel-SET
#      test (log 10.0) were ordered NOT run. Constants (verified against Microsoft
#      Learn, SystemParametersInfoA winuser.h "Window parameters" table,
#      https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-systemparametersinfoa):
#        SPI_GETFOREGROUNDLOCKTIMEOUT = 0x2000 (pvParam = pointer to a DWORD)
#        SPI_SETFOREGROUNDLOCKTIMEOUT = 0x2001 (pvParam = the timeout VALUE by value)
#      Sequence: GET original -> AllowSetForegroundWindow(ASFW_ANY) -> SET 0
#      -> GET (zero-readback, expect 0) -> SetForegroundWindow -> finally SET
#      original -> GET read-back must equal the original; a MISMATCH aborts
#      the capture as VALID=INVALID(lock timeout not restored). The ASFW_ANY
#      pre-step is required: the docs state the SET fails unless "the calling
#      thread is able to change the foreground window" - while the lock is
#      armed a background thread is not (observed: set-returned
#      False, read-back unchanged). If the SET is refused the rung simply
#      fails and the ladder falls through to rung c.
#      2B: also fixed a latent throw - [uint32]0xFFFFFFFF parses as int -1 in
#      PowerShell; both ASFW_ANY call sites (incl. rung c) use
#      [uint32]::MaxValue.
#      -TestRung b|c (test-only) skips the earlier rungs so one rung can be
#      exercised end to end; -TestRung b additionally REQUIRES -AllowSpiRung
#      (without it rung b is skipped with a printed notice and rung c runs).
#   c. AllowSetForegroundWindow(ASFW_ANY) + SwitchToThisWindow(h, true)
# NO synthetic keystrokes of any kind, no ShowWindow(SW_SHOW) (measured
# SW_SHOW from a background process arms the OS foreground lock
# and makes the very next SetForegroundWindow return False; minimised windows
# were already SW_RESTORE'd by the normalise step, so nothing needs showing),
# no window moves. The winning rung is logged (FOCUSRUNG a/b/c). If every
# round fails the capture stays VALID=INVALID(occluded) and the foreground
# owner is printed - never a faked pass, never an occluded frame.
# -NoForeground skips only the activation attempts; the verification ALWAYS
# runs, so with it the target must ALREADY be foreground. The gate result
# feeds FG-PRE; it is re-verified after the blit (FG-POST).
    if ($modeFocus) {
$fgOk = ([CapWin]::GetForegroundWindow() -eq $h)
$fgRung = $null
$fgRound = 0
for ($round = 1; -not $fgOk -and $round -le 3; $round++) {
    if ($NoForeground) { break }
    $fgRound = $round
    if ($TestRung) { Write-Host ("FOCUSLADDER test: -TestRung {0} - rungs before {0} SKIPPED" -f $TestRung) }
    # rung a: AttachThreadInput + SetForegroundWindow
    if (-not $TestRung) {
        $curTid = [CapWin]::GetCurrentThreadId()
        $fgProcId = [uint32]0
        $fgTid = [CapWin]::GetWindowThreadProcessId([CapWin]::GetForegroundWindow(), [ref]$fgProcId)
        $attached = $false
        if ($fgTid -ne 0 -and $fgTid -ne $curTid) { $attached = [CapWin]::AttachThreadInput($curTid, $fgTid, $true) }
        [void][CapWin]::SetForegroundWindow($h)
        Start-Sleep -Milliseconds 600
        if ($attached) { [void][CapWin]::AttachThreadInput($curTid, $fgTid, $false) }
        if ([CapWin]::GetForegroundWindow() -eq $h) { $fgOk = $true; $fgRung = "a"; break }
    }
    # rung b: clear the foreground lock timeout (no persistence), retry, restore.
    # OPT-IN (2C): runs ONLY with -AllowSpiRung - it mutates a GLOBAL OS
    # setting and is NOT PROVEN (see the ladder comments above).
    # GET uses the ref overload (pointer to a uint); SET uses the IntPtr
    # overload (the value by value) - see the overload comments in capwin-lib.ps1.
    if (($TestRung -eq "b") -and -not $AllowSpiRung) {
        Write-Host ("FOCUSLADDER b (round {0}) SKIPPED - rung b is OPT-IN and NOT PROVEN (pass -AllowSpiRung to exercise it); default ladder is a then c" -f $round)
    }
    if ($AllowSpiRung -and $TestRung -ne "c") {
        $spiBefore = [uint32]0
        [void][CapWin]::SystemParametersInfo(0x2000, 0, [ref]$spiBefore, 0)        # GET original
        # SPI_SETFOREGROUNDLOCKTIMEOUT fails unless "the calling thread is able to
        # change the foreground window" (Microsoft Learn, cited above) - a
        # background pwsh is not, while the lock is armed. ASFW_ANY grants it
        # (the same pre-step rung c uses below).
        [void][CapWin]::AllowSetForegroundWindow([uint32]::MaxValue)
        $spiSet = [CapWin]::SystemParametersInfo(0x2001, 0, [IntPtr]0, 0)          # SET 0 (value by value)
        $spiZeroReadback = [uint32]0
        [void][CapWin]::SystemParametersInfo(0x2000, 0, [ref]$spiZeroReadback, 0)  # GET, expect 0
        $spiReadback = [uint32]0
        $spiRestored = $false
        $bWon = $false
        try {
            [void][CapWin]::SetForegroundWindow($h)
            Start-Sleep -Milliseconds 600
            $bWon = ([CapWin]::GetForegroundWindow() -eq $h)
        } finally {
            [void][CapWin]::SystemParametersInfo(0x2001, 0, [IntPtr]$spiBefore, 0) # SET original (value by value)
            [void][CapWin]::SystemParametersInfo(0x2000, 0, [ref]$spiReadback, 0)  # GET, expect == original
            $spiRestored = ($spiReadback -eq $spiBefore)
        }
        Write-Host ("FOCUSLADDER b (round {0}) spi-before={1} spi-set=0 set-returned={2} zero-readback={3} restore-readback={4} restore={5} won={6}" -f
            $round, $spiBefore, $spiSet, $spiZeroReadback, $spiReadback, $(if ($spiRestored) { "OK" } else { "MISMATCH" }), $bWon)
        if (-not $spiRestored) {
            Write-Warning "LOCKTIMEOUT-RESTORE-MISMATCH: original SPI_GETFOREGROUNDLOCKTIMEOUT value $spiBefore was NOT restored (read-back $spiZeroReadback/$spiReadback) - the system foreground-lock timeout may still be changed; capture INVALID"
            Write-Host "VALID=INVALID(lock timeout not restored) (nothing saved: aborted before the blit)"
            exit 1
        }
        if ($bWon) { $fgOk = $true; $fgRung = "b"; break }
    }
    # rung c: AllowSetForegroundWindow(ASFW_ANY) + SwitchToThisWindow
    # (ASFW_ANY = 0xFFFFFFFF = [uint32]::MaxValue; 0xFFFFFFFF parses as int -1 in PS)
    [void][CapWin]::AllowSetForegroundWindow([uint32]::MaxValue)
    [void][CapWin]::SwitchToThisWindow($h, $true)
    Start-Sleep -Milliseconds 600
    if ([CapWin]::GetForegroundWindow() -eq $h) { $fgOk = $true; $fgRung = "c"; break }
}
$fgPreOk = $fgOk
if ($fgPreOk) {
    if ($fgRung) {
        Write-Host ("FOCUSRUNG {0} (round {1})" -f $fgRung, $fgRound)
        Write-Host ("VALIDITY FG-PRE foreground=True (handle {0}, rung {1} round {2}) PASS" -f $h, $fgRung, $fgRound)
    } else {
        Write-Host "FOCUSRUNG already-foreground (no activation attempt made)"
        Write-Host ("VALIDITY FG-PRE foreground=True (handle {0}, already foreground) PASS" -f $h)
    }
} else {
    $fgOwnerH = [CapWin]::GetForegroundWindow()
    $fgOwnerPid = [uint32]0
    [void][CapWin]::GetWindowThreadProcessId($fgOwnerH, [ref]$fgOwnerPid)
    $fgOwnerProc = "unknown"
    try { $fgOwnerProc = (Get-Process -Id $fgOwnerPid -ErrorAction Stop).Name } catch { }
    Write-Host ("VALIDITY FG-PRE foreground=False (handle {0}, all {1} rounds failed) FAIL" -f $h, $fgRound)
    Write-Host ("FOREGROUND-OWNER handle={0} pid={1} process={2} (rounds exhausted; no faked pass)" -f $fgOwnerH, $fgOwnerPid, $fgOwnerProc)
}
    if (-not $fgPreOk) {
        Write-Host "VALID=INVALID(occluded) (nothing saved: aborted before the blit)"
        exit 1
    }
    }
    if ($SettleMs -gt 0) { Start-Sleep -Milliseconds $SettleMs }

# ---- capture ------------------------------------------------------------------
# V1: the DWM visible-rect size vs the window-rect size. For a healthy
# window the two APIs agree within the invisible border delta; for a
# phantom-stranded window they disagree by hundreds of px (the phantom-monitor
# bug: 2578x1398 measured vs 2062x1118 real, ~40 px black gutters).
$wr = New-Object CapWin+RECT
[void][CapWin]::GetWindowRect($h, [ref]$wr)
$wrW = $wr.Right - $wr.Left
$wrH = $wr.Bottom - $wr.Top
$er = Get-VisibleRect $h
$dwW = $er.Right - $er.Left
$dwH = $er.Bottom - $er.Top
$v1Ok = (([Math]::Abs($dwW - $wrW)) -le 24) -and (([Math]::Abs($dwH - $wrH)) -le 24)
$v2Ok = ($state.InsideMonitor -ge 0)
$x = $er.Left; $y = $er.Top; $w = $dwW; $hgt = $dwH
if ($Crop.Count -eq 4) {
    $x += $Crop[0]; $y += $Crop[1]
    $w = [Math]::Min($Crop[2], $dwW - $Crop[0]); $hgt = [Math]::Min($Crop[3], $dwH - $Crop[1])
}
if ($w -le 0 -or $hgt -le 0) { throw "Empty capture area ($w x $hgt)." }

$bmp = New-Object System.Drawing.Bitmap $w, $hgt
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($x, $y, 0, 0, $bmp.Size)
$g.Dispose()

# Re-verify AFTER the blit: default path = TOP-POST (occlusion) + WINDOWRECT
# POST (never moved) + FOREGROUND-AFTER (focus untouched); legacy path = the
# old FG-POST foreground re-check.
if (-not $modeFocus) {
    # An occluder that crossed the window mid-capture invalidates the frame
    # even though the blit itself succeeded.
    $topPost = Test-TopUnoccluded $h
    $topPostOk = $topPost.ok
    if ($topPostOk) {
        Write-Host ("VALIDITY TOP-POST points={0} occluded=0 PASS" -f $topPost.points)
    } else {
        Write-Host ("VALIDITY TOP-POST FAIL (point {0},{1}: {2})" -f $topPost.x, $topPost.y, (TopFailReason $topPost))
    }
    # The window rect must be unchanged by the whole sequence (never moved).
    $statePost = Measure-WindowState $h $mons
    Write-Host ("WINDOWRECT POST L={0} T={1} R={2} B={3} ({4}x{5}) maximized={6} inVirtualScreen={7} insideMonitor={8}" -f
        $statePost.Rect.Left, $statePost.Rect.Top, $statePost.Rect.Right, $statePost.Rect.Bottom, $statePost.Width, $statePost.Height, [CapWin]::IsZoomed($h), $statePost.OnVirtualScreen, $statePost.InsideMonitor)
    # Focus must be untouched: that is the whole point of the no-focus path.
    $fgAfter = [CapWin]::GetForegroundWindow()
    $fgEqual = ($fgAfter -eq $fgBefore)
    if ($fgEqual) {
        Write-Host ("VALIDITY FOREGROUND before={0} after={0} (equal - focus untouched) PASS" -f $fgBefore.ToInt64())
    } else {
        Write-Host ("VALIDITY FOREGROUND before={0} after={1} (CHANGED) FAIL" -f $fgBefore.ToInt64(), $fgAfter.ToInt64())
    }
    if (-not $topPostOk) {
        Write-Host ("VALID=INVALID({0}) (nothing saved: an occluded frame is never evidence)" -f (TopFailReason $topPost))
        Write-Host "ACTION: an occluder crossed the target window mid-capture (a window dragged over it, a toast) - wait for it to clear and re-run."
        # exit skips the finally below - restore TOPMOST explicitly first.
        if ($topmostHeld) {
            $okRestore = Invoke-GuardedSwp $h ([IntPtr]::new(-2)) $swpNoActivate "hwnd=NOTOPMOST (explicit restore before INVALID exit)"
            Write-Host ("RAISE hwnd=NOTOPMOST (explicit restore before INVALID exit, noactivate) returned={0}" -f $okRestore)
            $topmostHeld = $false
        }
        exit 1
    }
} else {
    $fgPost = [CapWin]::GetForegroundWindow()
    $fgPostOk = ($fgPost -eq $h)
    Write-Host ("VALIDITY FG-POST foreground={0} {1}" -f $fgPostOk, $(if ($fgPostOk) { "PASS" } else { "FAIL" }))
}
} finally {
    # The target is NEVER left TOPMOST, even when the blit or an INVALID path
    # aborted mid-sequence.
    if ($topmostHeld) {
        $okRestore = Invoke-GuardedSwp $h ([IntPtr]::new(-2)) $swpNoActivate "hwnd=NOTOPMOST (restore after blit)"
        Write-Host ("RAISE hwnd=NOTOPMOST (restore after blit, noactivate) returned={0}" -f $okRestore)
    }
}

# ---- validity layer -----------------------------------------------------------
# Stats are computed on the in-memory bitmap BEFORE encoding.
$stats = Get-CaptureStats -Bmp $bmp -LitThreshold 24
$hash = Get-Fnv1aHash -Bmp $bmp
Write-Host ("VALIDITY V1 size {0}x{1} (DWM) vs windowrect {2}x{3} (delta<=24) {4}" -f $dwW, $dwH, $wrW, $wrH, $(if ($v1Ok) { "PASS" } else { "FAIL" }))
Write-Host ("VALIDITY V2 window inside physical monitor index={0} inVirtualScreen={1} {2}" -f $state.InsideMonitor, $state.OnVirtualScreen, $(if ($v2Ok) { "PASS" } else { "FAIL" }))
$edge = Test-EdgeBands -Bmp $bmp
Write-Host ("VALIDITY V3 edgeBands flatCount={0} (<2 required) {1}" -f $edge.FlatBands, $(if ($edge.Ok) { "PASS" } else { "FAIL" }))
$topOk = $true; $leftOk = $true; $centerOk = $true; $notBlack = $true
if ($profileName -eq "Studio") {
    $regions = Test-RegionStats -Bmp $bmp
    $topOk = $regions.Top.Distinct -ge 16
    $leftOk = $regions.Left.Distinct -ge 8
    $centerOk = -not (($regions.Center.MeanLum -gt 90) -and ($regions.Center.Distinct -lt 400))
    Write-Host ("VALIDITY TOP top24px distinctColors={0} meanLum={1} (>=16, chrome) {2}" -f $regions.Top.Distinct, $regions.Top.MeanLum, $(if ($topOk) { "PASS" } else { "FAIL" }))
    Write-Host ("VALIDITY LEFT left24px distinctColors={0} meanLum={1} (>=8) {2}" -f $regions.Left.Distinct, $regions.Left.MeanLum, $(if ($leftOk) { "PASS" } else { "FAIL" }))
    Write-Host ("VALIDITY CENTER centre60pct distinctColors={0} meanLum={1} (not light-panel) {2}" -f $regions.Center.Distinct, $regions.Center.MeanLum, $(if ($centerOk) { "PASS" } else { "FAIL" }))
} else {
    $notBlack = $stats.MeanLum -gt 5
    Write-Host ("VALIDITY NOTBLACK meanLum={0} (>5 required) {1}" -f $stats.MeanLum, $(if ($notBlack) { "PASS" } else { "FAIL" }))
}
if ($modeFocus) {
    $valid = $fgPreOk -and $fgPostOk -and $v1Ok -and $v2Ok -and $edge.Ok -and $topOk -and $leftOk -and $centerOk -and $notBlack
} else {
    # $topPreOk/$fgEqual failures already exited with "nothing saved"; the
    # reachable failures here are V1/V2/V3/chrome/all-black (or a foreground
    # change), which save the _INVALID frame for diagnosis.
    $valid = $topPreOk -and $topPostOk -and $fgEqual -and $v1Ok -and $v2Ok -and $edge.Ok -and $topOk -and $leftOk -and $centerOk -and $notBlack
}
# ---- save ---------------------------------------------------------------------
# An INVALID capture is saved as <name>_INVALID.<ext> (never the normal
# name) and kept for diagnosis; the script says which file it wrote.
$savePath = $Out
if (-not $valid) {
    $dir = [System.IO.Path]::GetDirectoryName($Out)
    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($Out)
    if ($dir) { $savePath = Join-Path $dir ($baseName + "_INVALID" + $mainExt) } else { $savePath = $baseName + "_INVALID" + $mainExt }
}
$viewPath = $null
$dir = Split-Path -Parent $savePath
if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
if ($Evidence) {
    $bmp.Save($savePath, [System.Drawing.Imaging.ImageFormat]::Png)
    $viewBase = [System.IO.Path]::GetFileNameWithoutExtension($savePath)
    $viewBase = $viewBase -replace '_INVALID$', ""
    if ($dir) { $viewPath = Join-Path $dir ($viewBase + ".view.jpg") } else { $viewPath = $viewBase + ".view.jpg" }
    $j = Save-CappedJpg -Src $bmp -Path $viewPath -StartQ $Quality -MaxKb $MaxKB
    Write-Host ("JPG q={0} scale={1} {2}x{3} {4} KB (cap {5}) [view copy]" -f $j.Q, ("{0:0.##}" -f $j.Scale), $j.W, $j.H, $j.Kb, $MaxKB)
} elseif ($Format -eq "png") {
    $bmp.Save($savePath, [System.Drawing.Imaging.ImageFormat]::Png)
} else {
    $j = Save-CappedJpg -Src $bmp -Path $savePath -StartQ $Quality -MaxKb $MaxKB
    Write-Host ("JPG q={0} scale={1} {2}x{3} {4} KB (cap {5})" -f $j.Q, ("{0:0.##}" -f $j.Scale), $j.W, $j.H, $j.Kb, $MaxKB)
}
$bmp.Dispose()

$fileBytes = (Get-Item -LiteralPath $savePath).Length
$fmtName = if ($Evidence) { "png" } else { $Format }
Write-Host ("CAPTURE {0} {1}x{2} meanLum={3} litFraction={4} distinctColors={5} minLum={6} maxLum={7} format={8} fileBytes={9} hash={10}" -f
    $savePath, $stats.Width, $stats.Height, $stats.MeanLum, $stats.LitFraction, $stats.DistinctColors, $stats.MinLum, $stats.MaxLum, $fmtName, $fileBytes, $hash)

$tokLo = [Math]::Ceiling($w / 32) * [Math]::Ceiling($hgt / 32)
$tokHi = [Math]::Ceiling($w / 28) * [Math]::Ceiling($hgt / 28)
Write-Host ("Captured '{0}' {1}x{2} (~{3}-{4} vision tokens{5})" -f $p.MainWindowTitle, $w, $hgt, $tokLo, $tokHi,
    $(if ($tokHi -gt 5120) { "; above the 5120 cap, will be downscaled - crop it" } else { "" }))

if ($valid) {
    Write-Host "Saved: $savePath"
    if ($viewPath) { Write-Host "Saved (view): $viewPath" }
} else {
    Write-Host "Saved (invalid): $savePath (kept for diagnosis; an invalid capture is never evidence)"
    if ($viewPath) { Write-Host "Saved (invalid view): $viewPath" }
}
if ($stats.LitFraction -lt 0.95) {
    Write-Warning ("litFraction {0} < 0.95 - capture may be occluded or all-black; re-run before using as evidence" -f $stats.LitFraction)
}
if (-not $valid) {
    $reason = "checks failed"
    if ($modeFocus) {
        if (-not $fgPreOk) { $reason = "occluded" }
        elseif (-not $fgPostOk) { $reason = "foreground changed" }
        elseif (-not $v1Ok) { $reason = "size mismatch" }
        elseif (-not $v2Ok) { $reason = "window not on physical monitor" }
        elseif (-not $edge.Ok) { $reason = "flat edge bands" }
        elseif ($profileName -eq "Studio" -and -not ($topOk -and $leftOk -and $centerOk)) { $reason = "chrome mismatch" }
        elseif ($profileName -eq "Generic" -and -not $notBlack) { $reason = "all-black" }
        Write-Host ("VALID=INVALID({0}) (FG-PRE={1} FG-POST={2} V1={3} V2={4} V3={5})" -f
            $reason, $(if ($fgPreOk) { "PASS" } else { "FAIL" }), $(if ($fgPostOk) { "PASS" } else { "FAIL" }),
            $(if ($v1Ok) { "PASS" } else { "FAIL" }), $(if ($v2Ok) { "PASS" } else { "FAIL" }), $(if ($edge.Ok) { "PASS" } else { "FAIL" }))
    } else {
        if (-not $fgEqual) { $reason = "foreground changed" }
        elseif (-not $v1Ok) { $reason = "size mismatch" }
        elseif (-not $v2Ok) { $reason = "window not on physical monitor" }
        elseif (-not $edge.Ok) { $reason = "flat edge bands" }
        elseif ($profileName -eq "Studio" -and -not ($topOk -and $leftOk -and $centerOk)) { $reason = "chrome mismatch" }
        elseif ($profileName -eq "Generic" -and -not $notBlack) { $reason = "all-black" }
        Write-Host ("VALID=INVALID({0}) (TOP-PRE={1} TOP-POST={2} FOREGROUND={3} V1={4} V2={5} V3={6})" -f
            $reason, $(if ($topPreOk) { "PASS" } else { "FAIL" }), $(if ($topPostOk) { "PASS" } else { "FAIL" }),
            $(if ($fgEqual) { "PASS" } else { "FAIL" }),
            $(if ($v1Ok) { "PASS" } else { "FAIL" }), $(if ($v2Ok) { "PASS" } else { "FAIL" }), $(if ($edge.Ok) { "PASS" } else { "FAIL" }))
    }
    exit 1
}
Write-Host "VALID=OK"
