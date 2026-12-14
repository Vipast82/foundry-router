# tools\capture_studio.ps1 - thin compatibility wrapper (kept for old
# evidence recipes); all real logic lives in tools\capture-window.ps1
# (DWM-based, multi-monitor safe, V1/V2/V3 + chrome validity gates, no
# synthetic input). -LitThreshold is accepted for old recipes but ignored.
param(
    [string]$Out = "tmp\studio_capture.png",
    [string]$WindowTitle = "Roblox Studio",
    [int]$DelayMs = 1500,
    [int]$LitThreshold = 24,
    [switch]$NoForeground,
    [switch]$ValidateOnly,
    [int]$ExpectedW = 0,
    [int]$ExpectedH = 0
)
$ErrorActionPreference = "Stop"
[void]$LitThreshold
$target = Join-Path $PSScriptRoot "capture-window.ps1"
if ($ValidateOnly) {
    & $target -ValidateOnly $Out -ExpectedW $ExpectedW -ExpectedH $ExpectedH
} else {
    # Named hashtable splat. (Array splat of argument strings mis-binds on
    # pwsh 7.6.6: from the 5th element on, tokens land in [int[]]$Crop.)
    $h = @{
        Process  = "RobloxStudio"
        Title    = $WindowTitle
        Evidence = $true
        Out      = $Out
        SettleMs = [int]$DelayMs
    }
    if ($NoForeground) { $h.NoForeground = $true }
    & $target @h
}
exit $LASTEXITCODE