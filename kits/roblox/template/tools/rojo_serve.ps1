#requires -version 7
<#
  rojo_serve.ps1 - start the one Rojo serve for this game (Rojo games only).

      pwsh -NoProfile -File tools\rojo_serve.ps1            # start it hidden, if none listens yet
      pwsh -NoProfile -File tools\rojo_serve.ps1 -Restart   # stop every rojo process, then start it

  The port comes from game.toml [ports] rojo. Run it from the main checkout only, never from a
  track worktree. The serve log goes to tmp\rojo_serve.log. Rules: docs/COORDINATOR_GUIDE.md
  (Rojo) and AGENT_RULES.md 27.
#>
param([switch]$Restart)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$toml = Get-Content -LiteralPath (Join-Path $repo 'game.toml') -Raw -Encoding utf8
$m = [regex]::Match($toml, '(?m)^\s*rojo\s*=\s*(\d+)')
if (-not $m.Success) { Write-Host 'ROJO-SERVE FAIL: game.toml has no [ports] rojo'; exit 1 }
$port = [int]$m.Groups[1].Value

$gitDir = "$(git rev-parse --git-dir 2>$null)" -replace '\\', '/'
if ($gitDir -match '/worktrees/') {
    Write-Host 'ROJO-SERVE FAIL: this is a worktree; serve from the main checkout only'
    exit 1
}

if ($Restart) {
    Get-Process rojo -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Milliseconds 500
}

$busy = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue
if ($busy) {
    Write-Host "ROJO-SERVE OK: something already listens on port $port (pid $($busy[0].OwningProcess)); not starting a second serve"
    exit 0
}

$null = New-Item -ItemType Directory -Force (Join-Path $repo 'tmp')
$log = Join-Path $repo 'tmp\rojo_serve.log'
$p = Start-Process -FilePath 'rojo' -ArgumentList @('serve', 'default.project.json', '--port', "$port") `
    -WorkingDirectory $repo -WindowStyle Hidden -RedirectStandardOutput $log `
    -RedirectStandardError (Join-Path $repo 'tmp\rojo_serve.err.log') -PassThru
Start-Sleep -Seconds 2
if ($p.HasExited) { Write-Host "ROJO-SERVE FAIL: rojo exited (code $($p.ExitCode)); see $log"; exit 1 }
Write-Host "ROJO-SERVE OK: pid $($p.Id) on port $port (log $log)"
exit 0
