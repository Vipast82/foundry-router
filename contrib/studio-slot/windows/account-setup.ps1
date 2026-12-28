# account-setup.ps1 (v0.181.353, Roblox game factory plan D62): set a Windows slot's lanes
# account and Studio account up again in their fresh profiles after a change of user. Run by
# `foundry-slot reseed` as the slot's administrator (the coordinator's ssh account, elevated),
# after its settings pull (the Studio account's place is the new owner's), never by hand with a
# secret on a command line.
#
#   account-setup.ps1 -Root C:\Foundry [-IfDue] [-SlotEnv <file>]
#
# studio-reset.ps1 (a full reset) deletes both profiles, makes fresh ones and sets the mark
# SetupDue (DWord 1) in HKLM\SOFTWARE\Foundry\StudioReset. With -IfDue and no mark this prints
# "account-setup: nothing due" and changes nothing. Else, in order:
#   1. it reads what the installer recorded in the admin-only folder
#      <Root>\studio-slot\account-setup: accounts.json (the two accounts, their SIDs, the venv
#      and the app folder), lanes.json (the lanes account's client settings) and studio.json (the
#      Studio account's, without its place; absent on a slot without a Studio account). The
#      folder and each file must be no link, owned by Administrators or SYSTEM, and writable by
#      no other account; each account must still have the SID recorded and be enabled, and the
#      two kept tasks ("Foundry lanes client", "Foundry Studio client") must be the installer's:
#      run as those accounts (S4U, Interactive), the recorded venv's python with
#      `-m foundry_client run --headless` in the recorded app folder (review fixes);
#   2. <Root>\secrets\lane gets its .foundry-keep again when it has none (as the installer's);
#      <Root>\secrets\lane\client-secrets.json gets new Kilo and OpenCode server passwords (24
#      random bytes each) and the Foundry keys from the admin's own pull
#      (<Root>\studio-slot\admin-secrets); the file is made in a folder only administrators may
#      open, gets its permissions there (the lanes account: Modify) and is moved into place;
#      as the lanes account (one-shot S4U tasks): its user variable ROKIT_ROOT is its Rokit home
#      <Root>\studio-slot\rokit and its user Path starts with that home's bin and <Root>\tools
#      (every process of that account finds rokit and its tools; Set-LanesRokitEnv), and its git
#      trusts C:/Foundry/* (safe.directory in its own ~\.gitconfig; a failure is a warning);
#   3. the lanes account's client.toml is written as that account (a one-shot S4U task:
#      `python -P -m foundry_client workstation settings --force-all`, every key from the
#      file), then the Studio account's with its place, universe and never-sync places from the
#      admin's pulled settings (-SlotEnv, default ~\.config\foundry-slot\slot.env; no place
#      there: the Studio reopen stays off, a warning, not a failure);
#   4. the task "Foundry lanes client" is started (stopped first when it runs, so its client
#      reads the new settings);
#   5. the SetupDue mark is cleared, and "account-setup: done" is its last line.
# v0.181.354 (D62 part 2): step 2 also makes the lanes key again (the router disabled the old one
# at the move, and the slot key is new): `python -P -m foundry_client.slot_lanes_key` (the venv's
# own foundry_client) asks the router with the slot key and writes the key into a folder only
# administrators may open; it moves to <Root>\studio-slot\lanes-key.txt with the lanes account on
# read (as the installer's), and "account-setup: lanes key made again" says so. Its failure is a
# FAIL (the lanes account could not pull the slot's secrets).
# The other modes (v0.181.354, each alone; no SetupDue needed unless said):
#   -WriteSlotKey   the slot key, one line on standard input (never an argument, never
#                   printed), written to <Root>\studio-slot\slot-key.txt (administrators and
#                   SYSTEM only, through an admin-only staging folder and a move); its last line
#                   is "account-setup: slot key written" (foundry-slot reseed --signout, before
#                   its settings pull)
#   -Mirror <dir>   a game mirror the reseed just made (<Root>\studio-slot\<Game>.git): no link
#                   in it, owned by administrators, nothing inherited, administrators and SYSTEM
#                   full, the lanes account (accounts.json's SID) read and list; nobody else.
#                   Its last line is "account-setup: mirror closed <dir> (...)"
#   -KeysOnly       (foundry-slot lane-keys, after the admin's pull; refused while SetupDue is
#                   set) only the FOUNDRY_KEY* entries of secrets\lane\client-secrets.json are
#                   written again from admin-secrets (the Kilo and OpenCode server passwords
#                   kept; same staging and move); "Foundry lanes client" restarts only when the
#                   file changed; "account-setup: warning: ..." for each key still missing, and
#                   "account-setup: keys done" last
#   -PlaceOnly      (foundry-slot reseed, after its settings pull and -IfDue, on every reseed of a
#                   slot with a Studio account, mark or not) only the Studio account's place,
#                   universe and never-sync places in its client.toml, from the pulled settings
#                   (-SlotEnv), written as that account (`workstation settings --force-all` with
#                   only those keys and auto_reopen; no place: auto_reopen off, place and
#                   universe 0, an "account-setup: place warning: ..." line, kept apart from
#                   the setup's "warning:" lines). The relay's reopen takes the place only from
#                   that client.toml, so a same-owner place change reaches it here. Its last line is
#                   "account-setup: studio place written for <account> (place <id>|no place)"
# Any failure prints "account-setup: FAIL <why>" and exits 1; the mark stays, so the next
# reseed runs it all again (new passwords too). No secret is ever printed.
# No lock of its own: foundry-slot runs it under the slot lock (one reseed at a time).
# Exit codes: 0 done or nothing due, 1 failed (the last line says why).
param(
    [string]$Root = "C:\Foundry",
    # only while studio-reset.ps1's SetupDue mark is set (foundry-slot reseed passes it)
    [switch]$IfDue,
    # the admin's own pulled settings (slot-secrets writes them)
    [string]$SlotEnv = (Join-Path $HOME ".config\foundry-slot\slot.env"),
    # v0.181.354 (D62): the other modes (the header)
    [switch]$KeysOnly,
    [switch]$WriteSlotKey,
    [string]$Mirror = "",
    [switch]$PlaceOnly
)
$ErrorActionPreference = "Stop"
function Say([string]$t) { [Console]::Out.WriteLine("account-setup: $t") }
function Fail([string]$t) { [Console]::Out.WriteLine("account-setup: FAIL $t"); exit 1 }

# ------------------------------------------------------------------ functions (v0.181.353, D62)
# The ones that touch the system (elevation, owners and ACLs, accounts, tasks, the registry
# mark) are small and named, so the tests replace them with stand-ins.
$MarkKey = "HKLM:\SOFTWARE\Foundry\StudioReset"
$Trusted = @("S-1-5-32-544", "S-1-5-18")       # Administrators, SYSTEM
$Utf8 = New-Object Text.UTF8Encoding $false

function Test-Elevated {
    $me = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}
function Test-SetupDue {
    $v = Get-ItemProperty -LiteralPath $MarkKey -Name SetupDue -ErrorAction SilentlyContinue
    return ($null -ne $v -and [int64]$v.SetupDue -ne 0)
}
function Clear-SetupDue { Remove-ItemProperty -LiteralPath $MarkKey -Name SetupDue -ErrorAction SilentlyContinue }
function Get-OwnerSid([string]$Path) {
    # the item's own owner (the caller has checked it is no link)
    return (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Value
}
function Get-WriterSids([string]$Path) {
    # the SIDs an allow entry gives any right to change the item (or, on a folder, what is in it)
    $mask = 0x2 -bor 0x4 -bor 0x10 -bor 0x40 -bor 0x100 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000 -bor 0x40000000
    $out = @()
    foreach ($r in (Get-Acl -LiteralPath $Path).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($r.AccessControlType -eq "Allow" -and ([int64]$r.FileSystemRights -band $mask)) { $out += $r.IdentityReference.Value }
    }
    return $out
}
function Get-AccountSid([string]$Name) {
    $u = Get-LocalUser -Name $Name -ErrorAction SilentlyContinue
    if ($u) { return $u.SID.Value }
    return ""
}
function Get-AccountEnabled([string]$Sid) {
    # $true or $false; $null when there is no such account
    $u = Get-LocalUser -SID $Sid -ErrorAction SilentlyContinue
    if (-not $u) { return $null }
    return [bool]$u.Enabled
}
function Get-KeptTask([string]$Name) {
    # the task in Task Scheduler's root folder (install\slot.ps1 registers it there), or $null
    return Get-ScheduledTask -TaskPath "\" -TaskName $Name -ErrorAction SilentlyContinue
}
function Assert-KeptTask([string]$Name, [hashtable]$Acct, [string]$Logon) {
    # install\slot.ps1 registers it with the principal "$env:COMPUTERNAME\<account>" (logon type
    # S4U for the lanes client, Interactive for the Studio client) and one action
    # <venv>\Scripts\pythonw.exe -m foundry_client run --headless in <Root>\app: its user must be
    # the recorded account (by name or SID), its logon type the installer's, and every action a
    # program from the recorded venv with exactly those arguments and that folder
    # (v0.181.353 (D62): the task runs with the settings this script writes)
    $t = Get-KeptTask $Name
    if (-not $t) { Fail "there is no task '$Name' in Task Scheduler's root folder: run install\slot.ps1 on this slot again" }
    $u = [string]$t.Principal.UserId
    $ok = @($Acct.Name, "$env:COMPUTERNAME\$($Acct.Name)", ".\$($Acct.Name)", $Acct.Sid)
    if (-not $u -or ($ok -notcontains $u)) { Fail "the task '$Name' runs as '$u', not $($Acct.Name): run install\slot.ps1 on this slot again" }
    $lt = [string]$t.Principal.LogonType
    if ($lt -ne $Logon) { Fail "the task '$Name' logs on as '$lt', not $($Logon): run install\slot.ps1 on this slot again" }
    $exes = @((Join-Path $venv "Scripts\pythonw.exe"), (Join-Path $venv "Scripts\python.exe"))
    $acts = @($t.Actions)
    if ($acts.Count -eq 0) { Fail "the task '$Name' has no action: run install\slot.ps1 on this slot again" }
    foreach ($a in $acts) {
        $x = [string]$a.Execute
        if (-not $x -or ($exes -notcontains $x)) { Fail "the task '$Name' runs '$x', not the Foundry venv's python ($venv): run install\slot.ps1 on this slot again" }
        $g = [string]$a.Arguments
        if ($g -cne "-m foundry_client run --headless") { Fail "the task '$Name' runs the venv's python with '$g', not '-m foundry_client run --headless': run install\slot.ps1 on this slot again" }
        $w = ([string]$a.WorkingDirectory).TrimEnd('\')
        if ($w -ne $app) { Fail "the task '$Name' starts in '$w', not $($app): run install\slot.ps1 on this slot again" }
    }
}
function Find-Git {
    # git by its full path (Git for Windows' own folder first, then this account's PATH)
    $g = Join-Path $env:ProgramFiles "Git\cmd\git.exe"
    if (Test-Path -LiteralPath $g -PathType Leaf) { return $g }
    $c = Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return $c.Source }
    return ""
}
function Get-RokitEnvCommand([string]$Root) {
    # the fixed command the lanes account runs (only -Root goes into it, quoted): its user
    # variable ROKIT_ROOT, and its user Path with the Rokit home's bin and <Root>\tools first
    # (added when missing; its other entries kept in their order, without duplicates)
    $r = $Root.Replace("'", "''")
    return @"
`$ErrorActionPreference = 'Stop'
 try {
    `$h = '$r\studio-slot\rokit'
    `$want = @((`$h + '\bin'), '$r\tools')
    [Environment]::SetEnvironmentVariable('ROKIT_ROOT', `$h, 'User')
    `$cur = [Environment]::GetEnvironmentVariable('Path', 'User')
    `$keep = @()
    if (`$cur) {
        foreach (`$p in `$cur.Split(';')) {
            if (`$p -and (`$want -notcontains `$p.TrimEnd('\')) -and (`$keep -notcontains `$p)) { `$keep += `$p }
        }
    }
    [Environment]::SetEnvironmentVariable('Path', ((`$want + `$keep) -join ';'), 'User')
    exit 0
} catch { exit 1 }
"@
}
function Set-LanesRokitEnv([hashtable]$Acct) {
    # v0.181.353 (D62, review): the lanes account's own user environment (its HKCU\Environment,
    # written by that account in a one-shot task): its client's Rojo, the lanes' toolchain jobs
    # and the gate's commands over ssh find rokit and the tools it installed, in a fresh profile.
    # Windows PowerShell by its full path, the command encoded (no quoting, nothing read from a
    # file another account writes)
    $ps = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes((Get-RokitEnvCommand $Root)))
    $rc = Invoke-AsAccount $Acct @("-NoProfile", "-NonInteractive", "-EncodedCommand", $enc) $ps
    if ($rc -eq -1 -or $rc -ge 2147483648) {
        $code = ""
        if ($rc -ge 2147483648) { $code = " (0x{0:X8})" -f $rc }
        Fail "setting $($Acct.Name)'s ROKIT_ROOT and Path did not run$code (Task Scheduler needs 'Log on as a batch job' for $($Acct.Name): Local Security Policy)"
    }
    if ($rc -ne 0) { Fail "setting $($Acct.Name)'s ROKIT_ROOT and Path failed (exit $rc)" }
}
function Invoke-Native([string]$Exe, [string[]]$A) {
    # a native tool's error text never ends the script here (Windows PowerShell 5.1 turns
    # redirected stderr into errors); its exit code is returned
    $eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { & $Exe @A 2>&1 | Out-Null; $rc = $LASTEXITCODE } catch { $rc = 1 } finally { $ErrorActionPreference = $eap }
    $global:LASTEXITCODE = 0
    return $rc
}
function Invoke-Icacls([string[]]$A) {
    $rc = Invoke-Native "icacls.exe" $A
    if ($rc -ne 0) { Fail "icacls $($A[0]) $($A[1]) exited $rc" }
}
function Test-Link([string]$Path) {
    try { return ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) -ne 0 } catch { return $false }
}
function Assert-AdminOnly([string]$Path) {
    # no link, owned by Administrators or SYSTEM, and no other account may change it
    if (Test-Link $Path) { Fail "$Path is a link (junction or symbolic link): run install\slot.ps1 on this slot again" }
    $o = ""
    try { $o = [string](Get-OwnerSid $Path) } catch { $o = "" }
    if ($Trusted -notcontains $o) { Fail "$Path is owned by $(if ($o) { $o } else { 'an owner that cannot be read' }), not Administrators or SYSTEM: run install\slot.ps1 on this slot again" }
    $w = $null
    try { $w = @(Get-WriterSids $Path) } catch { Fail "the permissions of $Path cannot be read ($($_.Exception.Message))" }
    foreach ($s in $w) {
        if ($Trusted -notcontains $s -and $s -ne "S-1-3-0") { Fail "$Path may be changed by $s (not only Administrators and SYSTEM): run install\slot.ps1 on this slot again" }
    }
}
function Read-SetupFile([string]$Path, [switch]$Optional) {
    if (-not (Test-Path -LiteralPath $Path)) {
        if ($Optional) { return $null }
        Fail "no $Path (the installer's record of the accounts' setup): run install\slot.ps1 on this slot again (v0.181.353 or newer)"
    }
    Assert-AdminOnly $Path
    $t = [IO.File]::ReadAllText($Path, $Utf8)
    try { $o = $t | ConvertFrom-Json } catch { Fail "$Path is not JSON: run install\slot.ps1 on this slot again" }
    if ($null -eq $o) { Fail "$Path is empty: run install\slot.ps1 on this slot again" }
    return @{ Text = $t; Doc = (ConvertTo-Hash $o) }
}
function ConvertTo-Hash($o) {
    # what ConvertFrom-Json gave, as ordered dictionaries and plain arrays (no PSObject wrapper
    # that Windows PowerShell 5.1's ConvertTo-Json would write as {"value": ..., "Count": ...})
    if ($null -eq $o) { return $null }
    if ($o -is [System.Management.Automation.PSCustomObject]) {
        $h = [ordered]@{}
        foreach ($p in $o.PSObject.Properties) { $h[$p.Name] = ConvertTo-Hash $p.Value }
        return $h
    }
    if ($o -is [System.Collections.IList]) {
        $l = New-Object System.Collections.ArrayList
        foreach ($x in $o) { [void]$l.Add((ConvertTo-Hash $x)) }
        return , $l.ToArray()
    }
    return $o
}
function New-Password {
    # 24 bytes from the OS's cryptographic generator (never Get-Random), base64url without '='
    $b = New-Object byte[] 24
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($b) } finally { $rng.Dispose() }
    [Convert]::ToBase64String($b).TrimEnd("=").Replace("+", "-").Replace("/", "_")
}
function Read-SlotPlace([string]$File) {
    # the slot's place from the admin's pulled router settings (install\slot.ps1's parsing)
    $out = @{ place = [int64]0; universe = [int64]0; never = [object[]]@() }
    if (-not $File -or -not (Test-Path -LiteralPath $File)) { return $out }
    foreach ($line in [IO.File]::ReadAllLines($File, $Utf8)) {
        if ($line -match '^STUDIO_OPEN=.*placeId:(\d{1,16})') { $out.place = [int64]$Matches[1] }
        if ($line -match '^STUDIO_OPEN=.*universeId:(\d{1,16})') { $out.universe = [int64]$Matches[1] }
        if ($line -match "^ROJO_NEVER_PLACE_IDS='?([0-9 ]*)'?") {
            $l = New-Object System.Collections.ArrayList
            foreach ($n in $Matches[1].Split(" ", [StringSplitOptions]::RemoveEmptyEntries)) { [void]$l.Add([int64]$n) }
            $out.never = $l.ToArray()
        }
    }
    return $out
}
function Write-Private([string]$Path, [string]$Text, [string]$Also = "", [string]$AlsoRights = "R") {
    # install\slot.ps1's Write-Private: the file is made in a new folder of the Foundry root that
    # only administrators and SYSTEM may open, gets its own permissions there (owner
    # administrators, nothing inherited, administrators and SYSTEM full, -Also <SID> with
    # -AlsoRights), then moves into place (a move on one disk keeps them); never readable by
    # another account, not even for a moment. A link at the path or as its folder is refused
    $dir = Split-Path -Parent $Path
    foreach ($x in $dir, $Path) {
        if ((Test-Path -LiteralPath $x) -and (Test-Link $x)) { Fail "$x is a link (junction or symbolic link): remove it, then let the coordinator try again" }
    }
    $stage = Join-Path $Root (".new-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $stage -ErrorAction Stop | Out-Null
    try {
        Invoke-Icacls @($stage, "/inheritance:r", "/grant:r", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F", "/L")
        $tmp = Join-Path $stage (Split-Path -Leaf $Path)
        $fs = New-Object IO.FileStream($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $b = $Utf8.GetBytes($Text); $fs.Write($b, 0, $b.Length) } finally { $fs.Dispose(); $b = $null }
        $grants = @("*S-1-5-32-544:(F)", "*S-1-5-18:(F)")
        if ($Also) { $grants += "*${Also}:($AlsoRights)" }
        Invoke-Icacls @($tmp, "/setowner", "*S-1-5-32-544", "/L")
        Invoke-Icacls (@($tmp, "/inheritance:r", "/grant:r") + $grants + @("/L"))
        # the folder again, right before the move (the lanes account may empty secrets\lane
        # and make it a junction since the check above)
        foreach ($x in $dir, $Path) {
            if ((Test-Path -LiteralPath $x) -and (Test-Link $x)) { Fail "$x is a link (junction or symbolic link): remove it, then let the coordinator try again" }
        }
        if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Force }
        try { [IO.File]::Move($tmp, $Path) } catch { Fail "$Path could not be put in place ($($_.Exception.Message))" }
    } finally {
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
}
function Invoke-AsAccount([hashtable]$Acct, [string[]]$PyArgs, [string]$Exe = "") {
    # install\slot.ps1's Invoke-AsAccount: the venv's python with $PyArgs, run as that account
    # (a one-shot task, S4U, not elevated), so this elevated script never reads or writes in a
    # profile that account controls. Its exit code; -1 when it did not run within 5 minutes;
    # 2147483648 or more when Task Scheduler could not start it ($Exe in place of python when
    # given)
    $tn = "Foundry setup " + [guid]::NewGuid().ToString("N").Substring(0, 8)
    $argText = ($PyArgs | ForEach-Object { if ($_ -match '[\s"]') { '"' + $_.Replace('"', '\"') + '"' } else { $_ } }) -join " "
    if ($Exe) { $act = New-ScheduledTaskAction -Execute $Exe -Argument $argText -WorkingDirectory $app }
    else { $act = New-ScheduledTaskAction -Execute $py -Argument ("-P " + $argText) -WorkingDirectory $app }
    $prin = New-ScheduledTaskPrincipal -UserId $Acct.Full -LogonType S4U -RunLevel Limited
    $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $tn -Action $act -Principal $prin -Settings $set -Force | Out-Null
    try {
        $t0 = (Get-Date).AddSeconds(-2)
        Start-ScheduledTask -TaskName $tn | Out-Null
        $deadline = (Get-Date).AddMinutes(5)
        do {
            Start-Sleep -Milliseconds 500
            $state = [string](Get-ScheduledTask -TaskName $tn).State
            $info = Get-ScheduledTaskInfo -TaskName $tn
        } while ((Get-Date) -lt $deadline -and ($state -eq "Running" -or $state -eq "Queued" -or $info.LastRunTime -lt $t0))
        # the result once it is final: a read between "running" and "done" gives 267009
        # (0x41301, running) or 267011 (0x41303, not yet run)
        for ($i = 0; $i -lt 20; $i++) {
            $info = Get-ScheduledTaskInfo -TaskName $tn
            $r = [int64]$info.LastTaskResult
            if ($r -lt 0) { $r += 4294967296 }
            if ($info.LastRunTime -ge $t0 -and $r -ne 267009 -and $r -ne 267011) { break }
            Start-Sleep -Milliseconds 500
        }
        if ($info.LastRunTime -lt $t0 -or $r -eq 267009 -or $r -eq 267011) { return -1 }
        return $r
    } finally {
        Unregister-ScheduledTask -TaskName $tn -Confirm:$false -ErrorAction SilentlyContinue
    }
}
function Write-AccountSettings([hashtable]$Acct, [string]$Json) {
    # install\slot.ps1's Write-AccountSettings: `foundry_client workstation settings` for that
    # account's own client.toml, run as that account, with every key of the file forced (its
    # fresh profile holds nothing to keep; a retry overwrites what a failed try wrote). The
    # settings (no secret) in a file the account reads, removed after
    if (Test-Link $setupDir) { Fail "$setupDir is a link (junction or symbolic link): remove it, then let the coordinator try again" }
    New-Item -ItemType Directory -Force -Path $setupDir | Out-Null
    $f = Join-Path $setupDir "$($Acct.Name)-client-settings.json"
    if (Test-Link $f) { Fail "$f is a link (junction or symbolic link): remove it, then let the coordinator try again" }
    [IO.File]::WriteAllText($f, $Json, $Utf8)
    try {
        $rc = Invoke-AsAccount $Acct @("-m", "foundry_client", "workstation", "settings", "--settings", $f,
                                       "--report-change", "--force-all")
    } finally {
        Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue
    }
    if ($rc -eq -1 -or $rc -ge 2147483648) {
        $code = ""
        if ($rc -ge 2147483648) { $code = " (0x{0:X8})" -f $rc }
        Fail "writing $($Acct.Name)'s client settings did not run$code (Task Scheduler needs 'Log on as a batch job' for $($Acct.Name): Local Security Policy)"
    }
    if ($rc -ne 0 -and $rc -ne 10) { Fail "writing $($Acct.Name)'s client settings failed (exit $rc; run 'python -m foundry_client workstation settings' as $($Acct.Name) to see why)" }
}
function Start-LanesClient {
    # its client reads the new settings at its start: a running one (the task's boot start in
    # the fresh profile) is stopped first
    $t = Get-ScheduledTask -TaskName "Foundry lanes client" -ErrorAction SilentlyContinue
    if (-not $t) { Fail "there is no task 'Foundry lanes client': run install\slot.ps1 on this slot again" }
    if ([string]$t.State -eq "Running") {
        Stop-ScheduledTask -TaskName "Foundry lanes client" -ErrorAction SilentlyContinue
        Say "stopped the lanes account's client (it starts again with its new settings)"
    }
    try { Start-ScheduledTask -TaskName "Foundry lanes client" -ErrorAction Stop }
    catch { Fail "the task 'Foundry lanes client' did not start ($($_.Exception.Message))" }
}

# ------------------------------------------------------------------ v0.181.354 (D62 part 2)
$nameRx = '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$'
$sidRx = '^S-1-5-21-\d+-\d+-\d+-\d+$'
$KeyRx = '^[A-Za-z0-9_-]{20,200}$'
function Read-InputLine {
    # one line of standard input (the slot key: never an argument)
    return [Console]::In.ReadLine()
}
function Read-AdminKeys($Into) {
    # the Foundry keys from the admin's own pull (admin-secrets), a warning for each missing
    foreach ($p in @(@("FOUNDRY_KEY_KILO", "foundry_key_kilo.txt"), @("FOUNDRY_KEY_OPENCODE", "foundry_key_opencode.txt"))) {
        $f = Join-Path $adminSec $p[1]
        if ((Test-Path -LiteralPath $f -PathType Leaf) -and -not (Test-Link $f)) {
            $Into[$p[0]] = ([IO.File]::ReadAllText($f, $Utf8)).Trim()
        } else {
            Say "warning: no $($p[1]) in $adminSec yet (press Lanes: on for the slot on Access -> Machines): the lanes account's client has no $($p[0])"
        }
    }
}
function New-AdminStage {
    # a new folder of the Foundry root only administrators and SYSTEM may open
    $stage = Join-Path $Root (".new-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $stage -ErrorAction Stop | Out-Null
    Invoke-Icacls @($stage, "/inheritance:r", "/grant:r", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F", "/L")
    return $stage
}
function Invoke-LanesKeyHelper([string]$Out) {
    # the venv's python with its own foundry_client (no PYTHONPATH, -P: nothing from the folder
    # it runs in), started in the app folder (administrators write it); its exit code and output
    # (it never prints a key)
    $keep = @{}
    foreach ($n in "PYTHONPATH", "PYTHONSAFEPATH", "PYTHONIOENCODING") { $keep[$n] = [Environment]::GetEnvironmentVariable($n, "Process") }
    [Environment]::SetEnvironmentVariable("PYTHONPATH", $null, "Process")
    [Environment]::SetEnvironmentVariable("PYTHONSAFEPATH", "1", "Process")
    [Environment]::SetEnvironmentVariable("PYTHONIOENCODING", "utf-8", "Process")
    $eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    Push-Location -LiteralPath $app
    try {
        $o = @(& $py -P -m foundry_client.slot_lanes_key --out $Out --slot-root $slotDir 2>&1 | ForEach-Object { "$_" })
        $rc = $LASTEXITCODE
    } catch { $o = @($_.Exception.Message); $rc = 1 } finally {
        Pop-Location
        $ErrorActionPreference = $eap
        foreach ($n in $keep.Keys) { [Environment]::SetEnvironmentVariable($n, $keep[$n], "Process") }
    }
    $global:LASTEXITCODE = 0
    return @{ Rc = $rc; Text = ($o -join "`n") }
}
function Set-LanesKey([hashtable]$Acct) {
    # Contract 1: the lanes key made again with the (new) slot key, moved to lanes-key.txt with
    # the lanes account on read (install\slot.ps1's lanes-key step)
    $stage = New-AdminStage
    try {
        $tmp = Join-Path $stage "lanes-key.txt"
        $r = Invoke-LanesKeyHelper $tmp
        $why = @(([string]$r.Text).Split("`n") | Where-Object { $_.Trim() } | Select-Object -Last 1)
        $why = (([string]($why -join "")) -replace '[\x00-\x1f\x7f]', ' ').Trim()
        if ($why.Length -gt 200) { $why = $why.Substring(0, 200) }
        if ($r.Rc -ne 0 -or -not (Test-Path -LiteralPath $tmp -PathType Leaf)) {
            Fail "the lanes key was not made again (slot_lanes_key exit $($r.Rc): $(if ($why) { $why } else { 'no output' })): $($Acct.Name) cannot pull the slot's secrets; the next reseed tries again"
        }
        $k = ([IO.File]::ReadAllText($tmp, $Utf8)).Trim()
        if ($k -cnotmatch $KeyRx) { $k = $null; Fail "the router's lanes key is not a client key: nothing written" }
        try { Write-Private (Join-Path $slotDir "lanes-key.txt") $k $Acct.Sid "R" } finally { $k = $null }
    } finally {
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
    Say "lanes key made again"
}
function Write-SlotKeyFromInput {
    # -WriteSlotKey: the slot key from standard input to slot-key.txt (administrators and
    # SYSTEM only), never printed
    $k = Read-InputLine
    if ($null -ne $k) { $k = ([string]$k).TrimEnd("`r", "`n") }
    if (-not $k -or $k -cnotmatch $KeyRx) { $k = $null; Fail "no slot key on standard input (20 to 200 letters, digits, _ and -)" }
    if (-not (Test-Path -LiteralPath $slotDir -PathType Container) -or (Test-Link $slotDir)) {
        $k = $null; Fail "$slotDir is not the slot's folder (missing, or a link): run install\slot.ps1 on this slot again"
    }
    try { Write-Private (Join-Path $slotDir "slot-key.txt") $k } finally { $k = $null }
    Say "slot key written"
}
function Read-LanesRecord {
    # the lanes account from the installer's record (admin-only), still the same SID
    if (-not (Test-Path -LiteralPath $specDir -PathType Container)) {
        Fail "no $specDir (the installer's record of the accounts' setup): run install\slot.ps1 on this slot again (v0.181.353 or newer)"
    }
    Assert-AdminOnly $specDir
    $a = (Read-SetupFile (Join-Path $specDir "accounts.json")).Doc
    $n = [string]$a["lanes_user"]; $s = [string]$a["lanes_sid"]
    if ($n -notmatch $nameRx -or $s -notmatch $sidRx) { Fail "accounts.json names no lanes account and SID: run install\slot.ps1 on this slot again" }
    if ((Get-AccountSid $n) -ne $s) { Fail "the local account $n is not the lanes account the installer set up (its SID differs or it is gone): run install\slot.ps1 on this slot again" }
    return @{ Name = $n; Sid = $s; Full = "$env:COMPUTERNAME\$n" }
}
function Assert-NoLinkTree([string]$Path) {
    # no junction or symbolic link anywhere in the folder (each item read before it is entered)
    $stack = New-Object System.Collections.Stack
    $stack.Push((New-Object IO.DirectoryInfo $Path))
    while ($stack.Count) {
        $d = $stack.Pop()
        if ($d.Attributes -band [IO.FileAttributes]::ReparsePoint) { Fail "$($d.FullName) is a link (junction or symbolic link): remove it, then let the coordinator try again" }
        foreach ($c in @($d.GetFileSystemInfos())) {
            if ($c.Attributes -band [IO.FileAttributes]::ReparsePoint) { Fail "$($c.FullName) is a link (junction or symbolic link): remove it, then let the coordinator try again" }
            if ($c -is [IO.DirectoryInfo]) { $stack.Push($c) }
        }
    }
}
function Set-MirrorAcl([string]$Path, [hashtable]$Acct) {
    # -Mirror (A-M1, B-10): a new game mirror, deny by default: administrators and SYSTEM full,
    # the lanes account read and list (slot-checkout, as it, fetches from it), nobody else (no
    # Users read, so the Studio account and any other account read nothing)
    $p = $Path.Replace('/', '\').TrimEnd('\')
    $leaf = ""; $parent = ""
    try { $leaf = Split-Path -Leaf $p; $parent = Split-Path -Parent $p } catch { }
    if ($parent -ine $slotDir -or $leaf -notmatch '^[A-Za-z0-9_][A-Za-z0-9_.-]*\.git$' -or $leaf -ieq "foundry.git") {
        Fail "-Mirror takes a game mirror $slotDir\<Game>.git (not $p)"
    }
    if (-not (Test-Path -LiteralPath $p -PathType Container)) { Fail "there is no game mirror $p" }
    Assert-NoLinkTree $p
    Invoke-Icacls @($p, "/setowner", "*S-1-5-32-544", "/T", "/L", "/Q")
    Invoke-Icacls @($p, "/inheritance:r", "/grant:r", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F", "*$($Acct.Sid):(OI)(CI)RX", "/L", "/Q")
    # what git init made in it inherits only those (its own entries replaced)
    if (@(Get-ChildItem -LiteralPath $p -Force).Count) { Invoke-Icacls @("$p\*", "/reset", "/T", "/L", "/Q") }
    Say "mirror closed $p (administrators and SYSTEM; $($Acct.Name) reads)"
}
function Read-LaneSecrets([string]$Path) {
    # the current secrets\lane\client-secrets.json's entries ("NAME": "text" only), or $null when
    # it is not there, too large or not that document: the lanes account may write it, so it is
    # read with care (never through a link, at most 64 KB)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    if (Test-Link $Path) { Fail "$Path is a link (junction or symbolic link): remove it, then let the coordinator try again" }
    if ((Get-Item -LiteralPath $Path -Force).Length -gt 65536) { return $null }
    try { $d = ConvertTo-Hash ([IO.File]::ReadAllText($Path, $Utf8) | ConvertFrom-Json) } catch { return $null }
    if (-not ($d -is [System.Collections.IDictionary]) -or -not ($d["foundry-client"] -is [System.Collections.IDictionary])) { return $null }
    $out = [ordered]@{}
    foreach ($k in @($d["foundry-client"].Keys)) {
        $v = $d["foundry-client"][$k]
        if ([string]$k -cmatch '^[A-Z][A-Z0-9_]{0,63}$' -and $v -is [string]) { $out[[string]$k] = $v }
    }
    return $out
}
function Get-StudioPlaceDoc([string]$Who) {
    # the Studio account's place keys from the admin's pulled settings (-SlotEnv): its place,
    # universe and never-sync places with the reopen on; no place: the reopen off (and, for
    # -PlaceOnly, place and universe 0, so no earlier place stays allowed), a warning
    $place = Read-SlotPlace $SlotEnv
    $st = [ordered]@{}
    if ($place.place -gt 0 -and $place.universe -gt 0) {
        $st["auto_reopen"] = $true
        $st["place_id"] = $place.place
        $st["universe_id"] = $place.universe
        $st["never_place_ids"] = $place.never
        $where = "place $($place.place)"
    } else {
        $st["auto_reopen"] = $false
        $st["place_id"] = [int64]0
        $st["universe_id"] = [int64]0
        $st["never_place_ids"] = $place.never
        $where = "no place"
        # -PlaceOnly's warnings are "place warning:" (the coordinator keeps them apart from the
        # setup's own "warning:" lines; v0.181.354)
        Say "$(if ($PlaceOnly) { 'place warning' } else { 'warning' }): the slot's router settings ($SlotEnv) name no place yet: $Who's Studio reopen and Studio gates stay off (set the slot's place on Access -> Machines; the next reseed's checkout reopens Studio)"
    }
    return @{ Studio = $st; Where = $where }
}
function Set-StudioPlace([hashtable]$Acct) {
    # -PlaceOnly (v0.181.354, D62): only those keys of the Studio account's client.toml
    $d = Get-StudioPlaceDoc $Acct.Name
    Write-AccountSettings $Acct (ConvertTo-Json -InputObject ([ordered]@{ studio = $d.Studio }) -Depth 5)
    Say "studio place written for $($Acct.Name) ($($d.Where))"
}
function Update-LaneKeys([hashtable]$Acct) {
    # -KeysOnly (Contract 4): the lane model keys again after Lanes: on, without the installer
    $laneDir = Join-Path (Join-Path $Root "secrets") "lane"
    foreach ($x in (Join-Path $Root "secrets"), $laneDir) {
        if (Test-Link $x) { Fail "$x is a link (junction or symbolic link): remove it, then let the coordinator try again" }
    }
    $storeFile = Join-Path $laneDir "client-secrets.json"
    $old = Read-LaneSecrets $storeFile
    if ($null -eq $old) { Fail "$storeFile cannot be read (missing, too large or not the client's secrets): the accounts' setup has not run; run install\slot.ps1 -Repair on this slot" }
    $vals = [ordered]@{}
    foreach ($n in "KILO_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD") {
        $v = $old[$n]
        if ($v -is [string] -and $v -cmatch '^[A-Za-z0-9_-]{20,128}$') { $vals[$n] = $v }
        else {
            $vals[$n] = New-Password
            Say "warning: $n in $storeFile was missing or not a password: a new one is written (the lanes account's client restarts with it)"
        }
    }
    Read-AdminKeys $vals
    $same = ($old.Count -eq $vals.Count)
    if ($same) { foreach ($k in $vals.Keys) { if (-not $old.Contains($k) -or ([string]$old[$k]) -cne ([string]$vals[$k])) { $same = $false } } }
    if ($same) {
        Say "the lanes account's Foundry keys are unchanged (its client keeps running)"
    } else {
        Write-Private $storeFile (ConvertTo-Json -InputObject ([ordered]@{ "foundry-client" = $vals })) $Acct.Sid "M"
        Say "wrote $storeFile (the Foundry keys; the Kilo and OpenCode server passwords kept)"
        Start-LanesClient
        Say "restarted the lanes account's client (task 'Foundry lanes client')"
    }
    $vals = $null; $old = $null
    Say "keys done"
}

# ------------------------------------------------------------------ the main flow
if (-not (Test-Elevated)) { Fail "run it as the slot's administrator, elevated" }
# v0.181.354 (D62): one mode at a time
if (@(@([bool]$IfDue, [bool]$KeysOnly, [bool]$WriteSlotKey, [bool]$Mirror, [bool]$PlaceOnly) | Where-Object { $_ }).Count -gt 1) {
    Fail "-IfDue, -KeysOnly, -WriteSlotKey, -Mirror and -PlaceOnly each go alone"
}
if ($IfDue -and -not (Test-SetupDue)) { Say "nothing due"; exit 0 }
$Root = $Root.Replace('/', '\').TrimEnd('\')
if ($Root -notmatch '^[A-Za-z]:\\[^:*?"<>|]*$' -or $Root -match '(^|\\)\.\.?(\\|$)') { Fail "-Root takes a plain drive path (not $Root)" }
$slotDir = Join-Path $Root "studio-slot"
$specDir = Join-Path $slotDir "account-setup"
$setupDir = Join-Path $slotDir "setup"
$adminSec = Join-Path $slotDir "admin-secrets"
# v0.181.354 (D62): the slot key (reseed --signout) and a new game mirror's permissions
if ($WriteSlotKey) { Write-SlotKeyFromInput; exit 0 }
if ($Mirror) { Set-MirrorAcl $Mirror (Read-LanesRecord); exit 0 }
if ($KeysOnly -and (Test-SetupDue)) {
    Fail "the accounts' setup is due (a change of user): the next reseed sets both accounts up again, with the keys"
}

# 1. the installer's record (admin-only)
if (-not (Test-Path -LiteralPath $specDir -PathType Container)) {
    Fail "no $specDir (the installer's record of the accounts' setup): run install\slot.ps1 on this slot again (v0.181.353 or newer)"
}
Assert-AdminOnly $specDir
$accounts = (Read-SetupFile (Join-Path $specDir "accounts.json")).Doc
$lanesSpec = Read-SetupFile (Join-Path $specDir "lanes.json")
$studioSpec = Read-SetupFile (Join-Path $specDir "studio.json") -Optional
$lanesUser = [string]$accounts["lanes_user"]; $lanesSid = [string]$accounts["lanes_sid"]
$studioUser = [string]$accounts["studio_user"]; $studioSid = [string]$accounts["studio_sid"]
if ($lanesUser -notmatch $nameRx -or $lanesSid -notmatch $sidRx) { Fail "accounts.json names no lanes account and SID: run install\slot.ps1 on this slot again" }
if ($studioUser -and ($studioUser -notmatch $nameRx -or $studioSid -notmatch $sidRx)) { Fail "accounts.json's Studio account or SID is not valid: run install\slot.ps1 on this slot again" }
if ($studioUser -and $studioUser -ieq $lanesUser) { Fail "accounts.json names $lanesUser as both the lanes and the Studio account" }
if ($studioUser -and -not $studioSpec) { Fail "no studio.json for the Studio account $studioUser in ${specDir}: run install\slot.ps1 on this slot again" }
if ($studioSpec -and -not $studioUser) { Fail "studio.json in $specDir but accounts.json names no Studio account: run install\slot.ps1 on this slot again" }
foreach ($k in "venv", "app") {
    $v = [string]$accounts[$k]
    if ($v -notmatch '^[A-Za-z]:\\[^:*?"<>|]*$' -or $v -match '(^|\\)\.\.?(\\|$)') { Fail "accounts.json's $k is not a plain drive path: run install\slot.ps1 on this slot again" }
}
$venv = ([string]$accounts["venv"]).TrimEnd('\')
$app = ([string]$accounts["app"]).TrimEnd('\')
$py = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py -PathType Leaf)) { Fail "no ${py}: run install\slot.ps1 on this slot again" }
# the same accounts (their SIDs) the installer set up: never another account of that name
$lanesAcct = @{ Name = $lanesUser; Sid = $lanesSid; Full = "$env:COMPUTERNAME\$lanesUser" }
if ((Get-AccountSid $lanesUser) -ne $lanesSid) { Fail "the local account $lanesUser is not the lanes account the installer set up (its SID differs or it is gone): run install\slot.ps1 on this slot again" }
$studioAcct = $null
if ($studioUser) {
    $studioAcct = @{ Name = $studioUser; Sid = $studioSid; Full = "$env:COMPUTERNAME\$studioUser" }
    if ((Get-AccountSid $studioUser) -ne $studioSid) { Fail "the local account $studioUser is not the Studio account the installer set up (its SID differs or it is gone): run install\slot.ps1 on this slot again" }
}
# both enabled (a disabled account's tasks never run: named here, not as a Task Scheduler
# right), and the two kept tasks still the installer's (before anything changes)
# (v0.181.354: -KeysOnly needs the lanes account and its task only, -PlaceOnly the Studio
# account and its task only)
if ($PlaceOnly -and -not $studioAcct) { Fail "accounts.json names no Studio account: there is no Studio place to write (run install\slot.ps1 -StudioUser <account> on this slot again)" }
foreach ($a in @($(if (-not $PlaceOnly) { $lanesAcct }), $(if (-not $KeysOnly) { $studioAcct }))) {
    if (-not $a) { continue }
    $on = Get-AccountEnabled $a.Sid
    if ($null -eq $on) { Fail "there is no local account $($a.Name) ($($a.Sid)): run install\slot.ps1 on this slot again" }
    if (-not $on) { Fail "$($a.Name) is disabled (an administrator turned it off): enable it, then reseed again" }
}
if (-not $PlaceOnly) { Assert-KeptTask "Foundry lanes client" $lanesAcct "S4U" }
if ($studioAcct -and -not $KeysOnly) { Assert-KeptTask "Foundry Studio client" $studioAcct "Interactive" }
Say "the installer's record of $lanesUser$(if ($studioUser) { " and $studioUser" }) read from $specDir"
# v0.181.354 (D62, Contract 4): -KeysOnly writes the lane model keys again, and nothing else
if ($KeysOnly) { Update-LaneKeys $lanesAcct; exit 0 }
# v0.181.354 (D62): -PlaceOnly writes the Studio account's place keys again, and nothing else
if ($PlaceOnly) { Set-StudioPlace $studioAcct; exit 0 }

# 2. the lanes account's client secrets: new server passwords, the admin's pulled Foundry keys
$sec = Join-Path $Root "secrets"
if (-not (Test-Path -LiteralPath $sec -PathType Container)) { Fail "no $sec (the lanes account's secrets folder): run install\slot.ps1 on this slot again" }
if (Test-Link $sec) { Fail "$sec is a link (junction or symbolic link): remove it, then run install\slot.ps1 on this slot again" }
$laneDir = Join-Path $sec "lane"
if (Test-Link $laneDir) { Fail "$laneDir is a link (junction or symbolic link): remove it, then let the coordinator try again" }
if (-not (Test-Path -LiteralPath $laneDir)) {
    New-Item -ItemType Directory -Path $laneDir -ErrorAction Stop | Out-Null      # as $sec (inherited)
} elseif (-not (Test-Path -LiteralPath $laneDir -PathType Container)) {
    Fail "$laneDir is not a folder: remove it, then let the coordinator try again"
}
# v0.181.353 (D62): the folder's .foundry-keep, as install\slot.ps1's Set-KeepFile writes it
# (owned by administrators, nothing inherited, administrators and SYSTEM full, Users read),
# before anything else goes in: studio-reset removes secrets\lane when it was a junction, and a
# folder that can be emptied can be made a junction again
$keep = Join-Path $laneDir ".foundry-keep"
if (Test-Link $keep) { Fail "$keep is a link (junction or symbolic link): remove it, then let the coordinator try again" }
if (-not (Test-Path -LiteralPath $keep)) {
    Write-Private $keep "Foundry keeps this folder from being empty (install\slot.ps1, v0.181.351). Do not remove it.`n" "S-1-5-32-545" "R"
}
$vals = [ordered]@{ KILO_SERVER_PASSWORD = (New-Password); OPENCODE_SERVER_PASSWORD = (New-Password) }
Read-AdminKeys $vals
$storeFile = Join-Path $laneDir "client-secrets.json"
Write-Private $storeFile (ConvertTo-Json -InputObject ([ordered]@{ "foundry-client" = $vals })) $lanesSid "M"
$vals = $null
Say "wrote $storeFile (new Kilo and OpenCode server passwords, the Foundry keys)"
# v0.181.354 (D62, Contract 1): the lanes key again, with the slot key the reseed wrote
Set-LanesKey $lanesAcct

# the lanes account's Rokit (outside its profile) and its git's trust, written by that account
Set-LanesRokitEnv $lanesAcct
Say "$lanesUser's ROKIT_ROOT is $Root\studio-slot\rokit; its Path starts with its bin and $Root\tools"
$gitExe = Find-Git
if (-not $gitExe) {
    Say "warning: git was not found: $lanesUser's git does not trust C:/Foundry/* (its checkouts fail until install\slot.ps1 runs again)"
} else {
    $rc = Invoke-AsAccount $lanesAcct @("config", "--global", "--replace-all", "safe.directory", "C:/Foundry/*", "^C:/Foundry/\*$") $gitExe
    if ($rc -ne 0) { Say "warning: $lanesUser's git did not trust C:/Foundry/* (exit ${rc}: a broken .gitconfig of $lanesUser, or Task Scheduler cannot run as it): its checkouts fail until it is fixed" }
    else { Say "$lanesUser's git trusts C:/Foundry/*" }
}

# 3. each account's client.toml, written as that account, every key forced
Write-AccountSettings $lanesAcct $lanesSpec.Text
Say "$lanesUser's client settings written (as $lanesUser)"
if ($studioAcct) {
    $sw = $studioSpec.Doc
    if (-not ($sw -is [System.Collections.IDictionary])) { Fail "studio.json is not a settings document: run install\slot.ps1 on this slot again" }
    if (-not ($sw["studio"] -is [System.Collections.IDictionary])) { $sw["studio"] = [ordered]@{} }
    # v0.181.354: the same keys -PlaceOnly writes (a fresh client.toml: no place keys when there
    # is no place, as before)
    $d = Get-StudioPlaceDoc $studioUser
    foreach ($k in @($d.Studio.Keys)) {
        if ($d.Where -eq "no place" -and $k -ne "auto_reopen") { continue }
        $sw["studio"][$k] = $d.Studio[$k]
    }
    $where = $d.Where
    Write-AccountSettings $studioAcct (ConvertTo-Json -InputObject $sw -Depth 10)
    Say "$studioUser's client settings written (as $studioUser; $where)"
}

# 4. the lanes account's client starts with its settings
Start-LanesClient
Say "started the lanes account's client (task 'Foundry lanes client')"

# 5. done: the mark goes only now
try { Clear-SetupDue } catch { Fail "could not clear the mark SetupDue in $MarkKey ($($_.Exception.Message))" }
Say "done"
exit 0
