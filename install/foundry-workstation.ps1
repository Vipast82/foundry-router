<#
.SYNOPSIS
  foundry-workstation: one command for a Windows workstation (Roblox game factory plan 9.2,
  v0.181.313), around install\workstation.ps1 and the Foundry Client.

.DESCRIPTION
    foundry-workstation install    [options]   a new workstation: asks for the router and the
                                               one-time code (Access -> Machines -> Add a
                                               workstation, system Windows)
    foundry-workstation update     [options]   move to the router's release and its settings,
                                               keep the tools as they are (no code)
    foundry-workstation repair     [options]   everything checked again, tools included (no code)
    foundry-workstation status                 the Foundry Client, its components, the router,
                                               this PC against the recommended specs, and the
                                               platform check
    foundry-workstation uninstall  -State keep|delete -Game keep|delete [-Yes]
                                               (also: --uninstall)

  The options go to install\workstation.ps1 as they are (-Router, -Root, -Components,
  -InstallAnyway, -AtBoot, ...). The GUI way stays the Foundry Client's Setup wizard.
  The installer puts this command on your PATH (<Root>\bin\foundry-workstation.cmd).
#>
$ErrorActionPreference = "Stop"
$verb = if ($args.Count) { [string]$args[0] } else { "" }
# @( ): one option stays a one-item array (a bare string would be splatted letter by letter)
$rest = @(if ($args.Count -gt 1) { $args[1..($args.Count - 1)] })
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$installer = Join-Path $here "workstation.ps1"

$self = $PSCommandPath
function Show-Help { Get-Help $self -Detailed | Out-String | Write-Host }
function Get-Root {
    for ($i = 0; $i -lt $rest.Count - 1; $i++) { if ([string]$rest[$i] -eq "-Root") { return [string]$rest[$i + 1] } }
    # this file lives in <Root>\app\install when the installer put it there
    $guess = Split-Path -Parent (Split-Path -Parent $here)
    if (Test-Path (Join-Path $guess "venv\Scripts\python.exe")) { return $guess }
    return "C:\Foundry"
}

switch -Regex ($verb) {
    '^(install)$' { & $installer @rest; exit $LASTEXITCODE }
    '^(update)$' { & $installer -Repair -SkipTools @rest; exit $LASTEXITCODE }
    '^(repair)$' { & $installer -Repair @rest; exit $LASTEXITCODE }
    '^(uninstall|--uninstall|-uninstall)$' { & $installer -Uninstall @rest; exit $LASTEXITCODE }
    '^(status)$' {
        $root = Get-Root
        $py = Join-Path $root "venv\Scripts\python.exe"
        if (-not (Test-Path $py)) { Write-Host "Foundry is not installed in $root (foundry-workstation install)"; exit 1 }
        Push-Location (Join-Path $root "app")
        try {
            & $py -m foundry_client status
            $rc = $LASTEXITCODE
            Write-Host ""
            & $py -m foundry_client doctor --platform
            if ($LASTEXITCODE -ne 0 -and $rc -eq 0) { $rc = $LASTEXITCODE }
        } finally { Pop-Location }
        exit $rc
    }
    '^(|-h|--help|help|-\?)$' { Show-Help; exit 0 }
    default { Write-Host "unknown command '$verb': install, update, repair, status or uninstall (foundry-workstation help)"; exit 2 }
}
