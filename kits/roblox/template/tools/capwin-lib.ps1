# capwin-lib.ps1 - Win32 P/Invoke helpers + image measurement functions
# for capture-window.ps1. Dot-sourced by capture-window.ps1, not run directly.
# (Own file so each script stays under the Windows Defender AMSI heuristic
#  threshold that blocks long P/Invoke-heavy scripts.)
# Register the Win32 helper once per PowerShell session (a session reuses its
# terminal; Add-Type twice with the same type name throws).
if (-not ("CapWin" -as [type])) {
    Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class CapWin {
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    public struct MONITORINFO {
        public int cbSize;
        public RECT rcMonitor;
        public RECT rcWork;
        public uint dwFlags; // bit 0 = primary
    }

    [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idSrc, uint idDst, bool fAttach);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmdShow);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr h);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr h, int x, int y, int w, int ht, bool repaint);
    [DllImport("dwmapi.dll")] public static extern int DwmGetWindowAttribute(IntPtr h, int attr, out RECT r, int size);
    [DllImport("user32.dll")] public static extern IntPtr MonitorFromWindow(IntPtr h, uint flags);
    [DllImport("shcore.dll")] public static extern int GetDpiForMonitor(IntPtr hMon, uint type, out uint dpiX, out uint dpiY);
    [DllImport("user32.dll")] public static extern bool EnumDisplayMonitors(IntPtr hdc, IntPtr lprcClip, MonitorEnumProc lpfnEnum, IntPtr dwData);
    public delegate bool MonitorEnumProc(IntPtr hMonitor, IntPtr hdc, ref RECT lprcMonitor, IntPtr dwData);
    [DllImport("user32.dll")] public static extern bool GetMonitorInfo(IntPtr hMonitor, ref MONITORINFO lpmi);
    // SystemParametersInfo overloads (foreground-lock timeout, focus rung b):
    //   SPI_GETFOREGROUNDLOCKTIMEOUT = 0x2000 - pvParam = POINTER to a DWORD
    //   SPI_SETFOREGROUNDLOCKTIMEOUT = 0x2001 - pvParam = the timeout VALUE
    //   (by value, i.e. a numeric pointer - never a ref).
    // Verified against Microsoft Learn, SystemParametersInfoA
    // (winuser.h), "Window parameters" table:
    // https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-systemparametersinfoa
    [DllImport("user32.dll")] public static extern bool SystemParametersInfo(uint uiAction, uint uiParam, ref uint pvParam, uint fWinIni);
    [DllImport("user32.dll")] public static extern bool SystemParametersInfo(uint uiAction, uint uiParam, IntPtr pvParam, uint fWinIni);
    [DllImport("user32.dll")] public static extern int AllowSetForegroundWindow(uint dwProcessId);
    [DllImport("user32.dll")] public static extern bool SwitchToThisWindow(IntPtr hWnd, bool fAltTab);
    // --- top-of-z-order (no activation) capture, closeout 5A -----------------
    // The default capture path must NEVER activate the target or send input:
    // it raises the window to the TOP of the z-order on its monitor and gates
    // on it being the top-most UNOBSCURED window there (TOP-PRE/TOP-POST).
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X; public int Y; }
    // SetWindowPos flags used: SWP_NOSIZE=0x1 | SWP_NOMOVE=0x2 | SWP_NOACTIVATE=0x10.
    // Insert-after handles: HWND_TOP=0, HWND_TOPMOST=-1, HWND_NOTOPMOST=-2.
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    // WindowFromPoint: top-most VISIBLE window whose rect contains the point,
    // or NULL if none. Click-through/transparent overlays do not register
    // (known limit - the vision loop is the backstop).
    [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(POINT pt);
    // GA_ROOT = 2: the root (top-level) ancestor of the handle.
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hWnd, uint gaFlags);
    // GWL_EXSTYLE = -20; WS_EX_TOPMOST = 0x0008 (used to prove the window was
    // NOT left top-most after a TOPMOST-hold capture).
    [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    // IsWindow: does the handle still exist (smoke-teardown check that our
    // own test windows were really closed)?
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr hWnd);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr hWnd, System.Text.StringBuilder lpString, int nMaxCount);
    // DWMWA_CLOAKED = 14: attribute is a DWORD (0 = not cloaked, non-zero = cloaked).
    // EntryPoint is REQUIRED: the real export is DwmGetWindowAttribute (same as
    // the RECT overload above); the C#-side name carries an "Int" suffix to
    // disambiguate the overloads, but without EntryPoint the marshaller looks
    // for "DwmGetWindowAttributeInt" and fails at call time.
    [DllImport("dwmapi.dll", EntryPoint = "DwmGetWindowAttribute")] public static extern int DwmGetWindowAttributeInt(IntPtr hWnd, int dwAttribute, out int pvAttribute, int cbAttribute);
}
"@
}

# Per-monitor v2 DPI awareness BEFORE any window/DPI call: GetWindowRect,
# GetMonitorInfo and CopyFromScreen must all agree in each monitor's real
# pixels (system-DPI virtualisation mis-frames a window whose monitor has a
# different scale than the primary - the phantom-monitor bug).
$prevCtx = [CapWin]::SetThreadDpiAwarenessContext([IntPtr]::new(-4))   # PER_MONITOR_AWARE_V2
if ($prevCtx -eq [IntPtr]::Zero) {
    [void][CapWin]::SetProcessDPIAware()
    Write-Host "DPI awareness: PerMonitorV2=False (SetThreadDpiAwarenessContext failed, fell back to system-aware)"
} else {
    Write-Host ("DPI awareness: PerMonitorV2=True (previous context 0x{0:X})" -f [int64]$prevCtx)
}

Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms   # SystemInformation.VirtualScreen
# Every physical monitor (raw EnumDisplayMonitors - includes phantom/virtual
# entries, so the caller can tell which are real). Per-monitor DPI via
# GetDpiForMonitor.
function Get-Monitors {
    $mons = New-Object System.Collections.Generic.List[object]
    $script:__monSink = $mons
    $cb = [CapWin+MonitorEnumProc] {
        param($hMonitor, $hdc, $lprcMonitor, $dwData)
        $mi = New-Object CapWin+MONITORINFO
        $mi.cbSize = [System.Runtime.InteropServices.Marshal]::SizeOf($mi)
        if ([CapWin]::GetMonitorInfo($hMonitor, [ref]$mi)) {
            $dpiX = [uint32]0
            $dpiY = [uint32]0
            [void][CapWin]::GetDpiForMonitor($hMonitor, 0, [ref]$dpiX, [ref]$dpiY)
            $script:__monSink.Add([pscustomobject]@{
                h = $hMonitor
                rc = $mi.rcMonitor
                work = $mi.rcWork
                primary = ($mi.dwFlags -band 1) -eq 1
                dpi = $dpiX
            })
        }
        return $true
    }
    [void][CapWin]::EnumDisplayMonitors([IntPtr]::Zero, [IntPtr]::Zero, $cb, [IntPtr]::Zero)
    return $mons
}

# Identify the work display by the CONFIG's PROPERTIES - never by monitor
# number or Windows display number (those change between boots; "display 4"
# in Windows settings is script index 3 on this machine today). Size and the
# primary flag must match exactly; abovePrimary (when true) additionally
# requires the monitor to sit directly above the primary: its bottom edge on
# the primary's top edge (+/-16 px) with horizontal overlap. Returns
# { Index = -1 | 0..n; Candidates = m } where Candidates counts size+primary
# matches before the position filter is applied.
function Find-WorkDisplayIndex([System.Collections.Generic.List[object]]$Monitors, $Cfg) {
    $primary = $null
    for ($i = 0; $i -lt $Monitors.Count; $i++) { if ($Monitors[$i].primary) { $primary = $Monitors[$i]; break } }
    $candidates = 0
    for ($i = 0; $i -lt $Monitors.Count; $i++) {
        $m = $Monitors[$i]
        $mw = $m.rc.Right - $m.rc.Left
        $mh = $m.rc.Bottom - $m.rc.Top
        if ($mw -ne [int]$Cfg.width -or $mh -ne [int]$Cfg.height -or ($m.primary -ne [bool]$Cfg.primary)) { continue }
        $candidates++
        if ($Cfg.abovePrimary) {
            if (-not $primary) { continue }
            $gap = $m.rc.Bottom - $primary.rc.Top
            if ($gap -lt -16 -or $gap -gt 16) { continue }
            $overlapX = [Math]::Min($m.rc.Right, $primary.rc.Right) - [Math]::Max($m.rc.Left, $primary.rc.Left)
            if ($overlapX -le 0) { continue }
        }
        return [pscustomobject]@{ Index = $i; Candidates = $candidates }
    }
    return [pscustomobject]@{ Index = -1; Candidates = $candidates }
}

# Visible bounds without the invisible resize border (DWMWA_EXTENDED_FRAME_BOUNDS).
function Get-VisibleRect([IntPtr]$Handle) {
    $r = New-Object CapWin+RECT
    if ([CapWin]::DwmGetWindowAttribute($Handle, 9, [ref]$r, 16) -ne 0) {
        [void][CapWin]::GetWindowRect($Handle, [ref]$r)
    }
    return $r
}

function Measure-WindowState([IntPtr]$Handle, [System.Collections.Generic.List[object]]$Monitors) {
    $rect = New-Object CapWin+RECT
    [void][CapWin]::GetWindowRect($Handle, [ref]$rect)
    $vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
    $onVirtualScreen = ($rect.Left -ge $vs.Left) -and ($rect.Top -ge $vs.Top) -and ($rect.Right -le $vs.Right) -and ($rect.Bottom -le $vs.Bottom)
    # The REAL check: the rect must be fully inside at least one PHYSICAL
    # monitor. The virtual screen contains phantom monitors, so a plain
    # on-virtual-screen test passes for a window stranded on a dead display.
    $insideMonitor = -1
    for ($i = 0; $i -lt $Monitors.Count; $i++) {
        $m = $Monitors[$i]
        # A maximised window's GetWindowRect includes the ~8 px invisible
        # (drop-shadow) border, so it legitimately overshoots the monitor
        # bounds - tolerate 9 px per side.
        if (($rect.Left -ge ($m.rc.Left - 9)) -and ($rect.Top -ge ($m.rc.Top - 9)) -and ($rect.Right -le ($m.rc.Right + 9)) -and ($rect.Bottom -le ($m.rc.Bottom + 9))) {
            $insideMonitor = $i
            break
        }
    }
    [pscustomobject]@{
        Rect = $rect
        Width = $rect.Right - $rect.Left
        Height = $rect.Bottom - $rect.Top
        OnVirtualScreen = $onVirtualScreen
        InsideMonitor = $insideMonitor
        Monitors = $Monitors
    }
}
# Luminance stats over the whole capture, computed on the in-memory bitmap
# BEFORE encoding so the stats and the file on disk describe the same
# pixels. BT.601 weights in x256 fixed point: lum = R*77 + G*150 + B*29
# (max 65280), so no per-pixel division is needed.
function Get-CaptureStats([System.Drawing.Bitmap]$Bmp, [int]$LitThreshold) {
    $region = [System.Drawing.Rectangle]::new(0, 0, $Bmp.Width, $Bmp.Height)
    $locked = $Bmp.LockBits($region, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $buffer = New-Object byte[] ($locked.Stride * $locked.Height)
    [System.Runtime.InteropServices.Marshal]::Copy($locked.Scan0, $buffer, 0, $buffer.Length) | Out-Null
    $Bmp.UnlockBits($locked)

    $sum = [long]0
    $lit = [long]0
    $minLum = 65535
    $maxLum = 0
    for ($i = 0; $i -lt $buffer.Length; $i += 4) {
        $r = [int]$buffer[$i + 2]
        $g = [int]$buffer[$i + 1]
        $b = [int]$buffer[$i]
        $lum = $r * 77 + $g * 150 + $b * 29
        $sum += $lum
        if ($lum -ge ($LitThreshold * 256)) { $lit++ }
        if ($lum -lt $minLum) { $minLum = $lum }
        if ($lum -gt $maxLum) { $maxLum = $lum }
    }
    $n = $Bmp.Width * $Bmp.Height
    # distinctColors: distinct BGRA values over the whole frame (a degenerate
    # frame is visible from the count without opening the image).
    $colors = New-Object System.Collections.Generic.HashSet[int]
    for ($i = 0; $i -lt $buffer.Length; $i += 4) {
        $packed = ([int]$buffer[$i] -shl 24) -bor ([int]$buffer[$i + 1] -shl 16) -bor ([int]$buffer[$i + 2] -shl 8) -bor [int]$buffer[$i + 3]
        [void]$colors.Add($packed)
    }
    @{
        Width = $Bmp.Width
        Height = $Bmp.Height
        MeanLum = [math]::Round($sum / ($n * 256), 2)
        LitFraction = [math]::Round($lit / $n, 4)
        DistinctColors = $colors.Count
        MinLum = [math]::Round($minLum / 256, 2)
        MaxLum = [math]::Round($maxLum / 256, 2)
    }
}

# FNV-1a 32 over the BGRA bytes of a 64x64 downscale: two captures with
# different content produce different hashes even when their size and
# luminance stats look alike (the scroll-sweep distinct-hashes check).
function Get-Fnv1aHash([System.Drawing.Bitmap]$Bmp) {
    $small = New-Object System.Drawing.Bitmap 64, 64
    $g = [System.Drawing.Graphics]::FromImage($small)
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::Bilinear
    $g.DrawImage($Bmp, 0, 0, 64, 64)
    $g.Dispose()
    $region = [System.Drawing.Rectangle]::new(0, 0, 64, 64)
    $locked = $small.LockBits($region, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $buf = New-Object byte[] ($locked.Stride * 64)
    [System.Runtime.InteropServices.Marshal]::Copy($locked.Scan0, $buf, 0, $buf.Length) | Out-Null
    $small.UnlockBits($locked)
    $h = [uint32]2166136261
    for ($i = 0; $i -lt $buf.Length; $i++) {
        $h = [uint32]((([long]$h -bxor [long]$buf[$i]) * 16777619) % 4294967296)   # FNV-1a mod 2^32 (0xFFFFFFFF is int32 = -1 in PS; use the modulus)
    }
    $small.Dispose()
    return ("{0:x8}" -f [uint32]$h)
}
# A mis-framed blit (window stranded on a phantom monitor) grabs an
# off-screen/transparent region: flat 1-colour strips near the window edge.
# The 8-px screen-edge band is NOT a reliable signal for a maximised window:
# the outer ~8-9 px on every side are the window's invisible border / drop
# shadow, flat on a PERFECT capture too. The signal that separates a
# mis-framed blit from a real capture (chrome / game content reaches the
# inside edge with many distinct colours) is the 40-px INNER strip (16-56 px
# from each edge). FLAT = one colour covers >= 0.97 of the strip or < 3
# distinct colours; 2+ flat sides = mis-framing.
function Test-EdgeBands([System.Drawing.Bitmap]$Bmp) {
    $region = [System.Drawing.Rectangle]::new(0, 0, $Bmp.Width, $Bmp.Height)
    $locked = $Bmp.LockBits($region, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $buf = New-Object byte[] ($locked.Stride * $locked.Height)
    [System.Runtime.InteropServices.Marshal]::Copy($locked.Scan0, $buf, 0, $buf.Length) | Out-Null
    $Bmp.UnlockBits($locked)
    $W = $Bmp.Width
    $H = $Bmp.Height
    $INNER0 = 16
    $INNER1 = 56
    $FRAC_FLAT = 0.97
    $DISTINCT_FLAT = 3
    $specs = @()
    $specs += @{ name = "top"; x0 = 0; x1 = $W; y0 = $INNER0; y1 = $INNER1 }
    $specs += @{ name = "bottom"; x0 = 0; x1 = $W; y0 = $H - $INNER1; y1 = $H - $INNER0 }
    $specs += @{ name = "left"; x0 = $INNER0; x1 = $INNER1; y0 = 0; y1 = $H }
    $specs += @{ name = "right"; x0 = $W - $INNER1; x1 = $W - $INNER0; y0 = 0; y1 = $H }
    $flatCount = 0
    foreach ($spec in $specs) {
        $counts = @{}
        $total = 0
        for ($y = $spec.y0; $y -lt $spec.y1; $y += 4) {
            for ($x = $spec.x0; $x -lt $spec.x1; $x += 4) {
                $idx = $y * $locked.Stride + $x * 4
                $packed = ([int]$buf[$idx] -shl 24) -bor ([int]$buf[$idx + 1] -shl 16) -bor ([int]$buf[$idx + 2] -shl 8) -bor [int]$buf[$idx + 3]
                if ($counts.ContainsKey($packed)) { $counts[$packed]++ } else { $counts[$packed] = 1 }
                $total++
            }
        }
        $topColor = -1
        $topCount = 0
        foreach ($k in $counts.Keys) {
            if ($counts[$k] -gt $topCount) { $topCount = $counts[$k]; $topColor = $k }
        }
        $frac = if ($total -gt 0) { [math]::Round($topCount / $total, 4) } else { 0 }
        $distinct = $counts.Count
        $flat = ($frac -ge $FRAC_FLAT) -or ($distinct -lt $DISTINCT_FLAT)
        if ($flat) { $flatCount++ }
        Write-Host ("EDGE {0} dominant=0x{1:X8} frac={2} distinct={3} {4}" -f $spec.name, ([int]$topColor), $frac, $distinct, $(if ($flat) { "FLAT" } else { "ok" }))
    }
    return [pscustomobject]@{ FlatBands = $flatCount; Ok = $flatCount -lt 2 }
}
# Content region checks: the edge strips cannot see an occluding OS panel
# that only covers PART of the frame (a Windows Start/Search panel over the
# viewport). Sample three regions of the SAME pixels that hit disk:
#   top    - top 24 px (Studio's title bar / chrome). A nearly-flat strip is
#            not Studio chrome -> chrome mismatch.
#   left   - left 24 px (Studio's viewport edge). Flat = mis-framed.
#   center - middle 60% box. A light, low-diversity panel dominating the
#            centre is an OS UI panel, not gameplay -> chrome mismatch.
#            (Dark scenes are unaffected: meanLum <= 90 short-circuits.)
function Test-RegionStats([System.Drawing.Bitmap]$Bmp) {
    $region = [System.Drawing.Rectangle]::new(0, 0, $Bmp.Width, $Bmp.Height)
    $locked = $Bmp.LockBits($region, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $buf = New-Object byte[] ($locked.Stride * $locked.Height)
    [System.Runtime.InteropServices.Marshal]::Copy($locked.Scan0, $buf, 0, $buf.Length) | Out-Null
    $Bmp.UnlockBits($locked)
    $W = $Bmp.Width
    $H = $Bmp.Height
    $stride = $locked.Stride
    function Region($X0, $Y0, $X1, $Y1) {
        $counts = @{}
        $total = 0
        $sum = [long]0
        for ($y = $Y0; $y -lt $Y1; $y += 2) {
            for ($x = $X0; $x -lt $X1; $x += 2) {
                $idx = $y * $stride + $x * 4
                $packed = ([int]$buf[$idx] -shl 24) -bor ([int]$buf[$idx + 1] -shl 16) -bor ([int]$buf[$idx + 2] -shl 8) -bor [int]$buf[$idx + 3]
                if ($counts.ContainsKey($packed)) { $counts[$packed]++ } else { $counts[$packed] = 1 }
                $r = [int]$buf[$idx + 2]
                $g = [int]$buf[$idx + 1]
                $b = [int]$buf[$idx]
                $sum += ($r * 77 + $g * 150 + $b * 29)
                $total++
            }
        }
        [pscustomobject]@{
            MeanLum = if ($total -gt 0) { [math]::Round($sum / ($total * 256), 2) } else { 0 }
            Distinct = $counts.Count
        }
    }
    $top = Region 0 0 $W 24
    $left = Region 0 0 24 $H
    $cx0 = [int]($W * 0.20)
    $cx1 = [int]($W * 0.80)
    $cy0 = [int]($H * 0.20)
    $cy1 = [int]($H * 0.80)
    $center = Region $cx0 $cy0 $cx1 $cy1
    @{ Top = $top; Left = $left; Center = $center }
}
# Encode a JPEG under a size cap: lower the quality by 5 down to 60, then
# downscale in 10% steps (min long edge 1200 px) until it fits. Returns the
# final q/scale/size so the caller can print the size line.
function Save-CappedJpg([System.Drawing.Bitmap]$Src, [string]$Path, [int]$StartQ, [int]$MaxKb) {
    $maxBytes = [long]$MaxKb * 1024
    $codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq "image/jpeg" }
    $q = $StartQ
    $scale = 1.0
    $work = $Src
    $own = $false
    while ($true) {
        $ep = New-Object System.Drawing.Imaging.EncoderParameters 1
        $ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, [long]$q)
        $ms = New-Object System.IO.MemoryStream
        $work.Save($ms, $codec, $ep)
        $size = $ms.Length
        $ms.Dispose()
        if ($size -le $maxBytes) { break }
        $longEdge = [Math]::Max($Src.Width, $Src.Height)
        $nextScale = $scale * 0.9
        if ($q -gt 60) {
            $q -= 5
        } elseif ($longEdge * $nextScale -lt 1200) {
            break   # min long edge reached; keep the best effort
        } else {
            $nw = [int]($Src.Width * $nextScale)
            $nh = [int]($Src.Height * $nextScale)
            $nb = New-Object System.Drawing.Bitmap $nw, $nh
            $g = [System.Drawing.Graphics]::FromImage($nb)
            $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBilinear
            $g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::Half
            $g.DrawImage($Src, 0, 0, $nw, $nh)
            $g.Dispose()
            if ($own) { $work.Dispose() }
            $work = $nb
            $own = $true
            $scale = $nextScale
        }
    }
    $wOut = $work.Width
    $hOut = $work.Height
    $work.Save($Path, $codec, $ep)
    if ($own) { $work.Dispose() }
    [pscustomobject]@{ Q = $q; Scale = $scale; W = $wOut; H = $hOut; Kb = [math]::Round($size / 1KB, 1) }
}

# ---- top-of-z-order probe (moved here from capture-window.ps1, closeout 5A) --
# Shared so tools\capwin_smoke.ps1 can dot-source this lib and call
# Test-TopUnoccluded directly on a live window (smoke case c) without
# running a full capture.
function Get-WindowProcInfo([IntPtr]$hInfo) {
    $ppid = [uint32]0
    [void][CapWin]::GetWindowThreadProcessId($hInfo, [ref]$ppid)
    $procName = "unknown"
    # The cast MUST be parenthesised: in argument mode "-Id [int]$ppid"
    # passes the literal string "[int]1234" (process name comes back
    # "unknown" forever); "([int]$ppid)" evaluates the cast first.
    try { $procName = (Get-Process -Id ([int]$ppid) -ErrorAction Stop).Name } catch { }
    # Title from the ROOT: WindowFromPoint can hit a child (client) window
    # whose own title is empty - the name we want is the top-level one.
    $titleH = [CapWin]::GetAncestor($hInfo, 2)
    if ($titleH -eq [IntPtr]::Zero) { $titleH = $hInfo }
    $sb = New-Object System.Text.StringBuilder 512
    [void][CapWin]::GetWindowTextW($titleH, $sb, $sb.Capacity)
    return @{ pid = [int]$ppid; process = $procName; title = $sb.ToString() }
}
function Test-TopUnoccluded([IntPtr]$hTarget) {
    $visible = [CapWin]::IsWindowVisible($hTarget)
    $cloaked = 0
    [void][CapWin]::DwmGetWindowAttributeInt($hTarget, 14, [ref]$cloaked, 4)   # DWMWA_CLOAKED
    if (-not $visible -or ($cloaked -ne 0)) {
        return @{ ok = $false; points = 0; reason = "hidden"; x = 0; y = 0; visible = [bool]$visible; cloaked = $cloaked; hitProcess = ""; hitTitle = ""; hitPid = 0; hit = [IntPtr]::Zero }
    }
    $rootTarget = [CapWin]::GetAncestor($hTarget, 2)   # GA_ROOT
    if ($rootTarget -eq [IntPtr]::Zero) { $rootTarget = $hTarget }
    # Sampling rect: the DWM visible rect (what is actually painted), with a
    # fallback to the plain window rect.
    $srect = $null
    try { $srect = Get-VisibleRect $hTarget } catch { $srect = $null }
    if (-not $srect -or (($srect.Right - $srect.Left) -lt 64) -or (($srect.Bottom - $srect.Top) -lt 64)) {
        $r2 = New-Object CapWin+RECT
        [void][CapWin]::GetWindowRect($hTarget, [ref]$r2)
        $srect = $r2
    }
    # Flat list of x,y pairs. (The "$pts += ,@(x, y)" idiom is NOT used: the
    # parser misparses "LHS += ,@( ... )" as a command expression, and a + or -
    # token inside the @(...) triggers stop-parsing semantics that corrupt the
    # expression - verified via AST inspection.)
    $pts = New-Object System.Collections.Generic.List[int]
    $n = 7; $pad = 2
    $x0 = $srect.Left + $pad; $y0 = $srect.Top + $pad
    $x1 = $srect.Right - $pad; $y1 = $srect.Bottom - $pad
    for ($i = 0; $i -lt $n; $i++) {
        for ($j = 0; $j -lt $n; $j++) {
            $pts.Add([int]($x0 + ($x1 - $x0) * $i / ($n - 1)))
            $pts.Add([int]($y0 + ($y1 - $y0) * $j / ($n - 1)))
        }
    }
    $ci = 8
    $pts.Add($srect.Left + $ci); $pts.Add($srect.Top + $ci)
    $pts.Add($srect.Right - $ci); $pts.Add($srect.Top + $ci)
    $pts.Add($srect.Left + $ci); $pts.Add($srect.Bottom - $ci)
    $pts.Add($srect.Right - $ci); $pts.Add($srect.Bottom - $ci)
    $pts.Add([int](($srect.Left + $srect.Right) / 2)); $pts.Add([int](($srect.Top + $srect.Bottom) / 2))
    $pointCount = [int]($pts.Count / 2)
    for ($k = 0; $k -lt $pts.Count; $k += 2) {
        $pt = New-Object CapWin+POINT
        $pt.X = $pts[$k]; $pt.Y = $pts[$k + 1]
        $hit = [CapWin]::WindowFromPoint($pt)
        if ($hit -eq [IntPtr]::Zero) {
            return @{ ok = $false; points = $pointCount; reason = "empty"; x = $pts[$k]; y = $pts[$k + 1]; visible = $true; cloaked = 0; hitProcess = ""; hitTitle = ""; hitPid = 0; hit = [IntPtr]::Zero }
        }
        if ($hit -ne $rootTarget) {
            $hitRoot = [CapWin]::GetAncestor($hit, 2)
            if ($hitRoot -ne $rootTarget) {
                $info = Get-WindowProcInfo $hit
                return @{ ok = $false; points = $pointCount; reason = "occluded"; x = $pts[$k]; y = $pts[$k + 1]; visible = $true; cloaked = 0; hitProcess = $info.process; hitTitle = $info.title; hitPid = $info.pid; hit = $hit }
            }
        }
    }
    return @{ ok = $true; points = $pointCount; reason = ""; x = 0; y = 0; visible = $true; cloaked = 0; hitProcess = ""; hitTitle = ""; hitPid = 0; hit = [IntPtr]::Zero }
}
function TopFailReason($r) {
    if ($r.reason -eq "occluded") { return ("occluded by {0} '{1}' handle {2}" -f $r.hitProcess, $r.hitTitle, $r.hit.ToInt64()) }
    if ($r.reason -eq "empty") { return ("occluded (no window at point {0},{1})" -f $r.x, $r.y) }
    if ($r.reason -eq "hidden") { return "window hidden or cloaked" }
    return "top-check failed"
}

