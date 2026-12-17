<#
.SYNOPSIS
  Foundry: turn a Windows machine into a Studio slot that holds lanes (Distributed Foundry
  phase b-5, docs/plans/DISTRIBUTED_FOUNDRY_PHASE_B.md B10). DRAFT: shipped and run only after
  the Linux pilot (b-4) passes (decision Db5); it has not run on a real Windows slot yet.

.DESCRIPTION
  The Windows twin of contrib/studio-slot/proxmox/setup-host.sh. One run, as an administrator,
  on a Windows 11 VM or PC that is ONLY a slot (its own Roblox account session and place):

    1. tools: Git and Python 3.12 (winget, at install\pins.env's versions where winget takes
       one), Node 22 from nodejs.org at NODE_VERSION (SHA-256 checked); Kilo and OpenCode at the pins, checked against the npm registry's integrity
    2. enrollment: trades the one-time code from Access -> Machines -> Add a Studio slot
       (OS: Windows) for this slot's key (a file only this user and SYSTEM can read; never
       printed). Run again WITHOUT a code it repairs / upgrades with the key it has.
       Then (v0.181.349, D49 W4) this PC is checked against the router's recommended specs
       (cores, RAM, disk, 40 GB free for a new slot, GPU, OS: foundry_client.slot_specs, the
       Linux spec-check's twin), before ssh, the accounts and the lanes and Studio grants. The
       router's values are kept in C:\Foundry\specs.json for `foundry-slot spec-check`. Below a
       minimum, or when the check cannot run, a new slot stops, naming the LOW lines or why
       (-InstallAnyway goes on; the slot keeps its enrolment, so no new code is needed); a slot
       already in service only warns. Before the enrolment writes in it, C:\Foundry is locked
       (administrators and SYSTEM write, other accounts read), as step 5 locks it again. Until a
       run went to the end on this PC, every item already in C:\Foundry is checked first: one
       another account owns (or a link) stops the run, naming it.
    3. ssh: the OpenSSH server, allowing the workstation keys the router hands out, and the
       scheduled task "Foundry slot keys" that keeps them in step every 5 minutes
       (install\slot-keys-win.py, the twin of the Linux foundry-slot-keys timer)
    4. Foundry at the router's version in C:\Foundry\app (a venv in C:\Foundry\venv)
    5. the game copy the coordinator pushes to, and the lane store that borrows its objects
    6. secrets: slot-secrets pulls this slot's values into C:\Foundry\secrets (ACL: the lanes
       account, administrators and SYSTEM)
    7. the lanes account's Foundry Client with [lane] on (127.0.0.1 only), started at boot; the
       Kilo and OpenCode server passwords and your client.toml edits are kept on a re-run
    8. tells the router the slot is ready, then `foundry-client doctor --platform`

  -StudioUser <account> (v0.181.345, D49 W2, D58/D59): the second, non-admin Windows account
  that runs Studio and holds the owner's Roblox sign-in (make it yourself, sign in to it once,
  install Roblox Studio there and sign in to Roblox). This installer then:
    - gives it the relay folder C:\Foundry\studio-slot\relay (that account may write, the
      lanes account may read, administrators and SYSTEM; nothing inherited);
    - writes its Foundry Client settings (in its own profile): no lanes, no servers, the
      Studio MCP relay on, readable by the lanes account too (studio.mcp_relay_reader), and the
      Studio reopen a slot gate asks for (the place from the slot's router settings, no idle
      wait, the TEST window title starting "[SLOT-");
    - starts that client when the account signs in (task "Foundry Studio client");
    - sets the lanes account's client up to serve the game copy with Rojo;
    - tells the router Studio gates run here (studio_gate) once the slot's place is set and
      that account's client has written its relay file (sign in to it, then run this again);
    - v0.181.348 (D61): names it in slot.env (STUDIO_USER), installs studio-reset.ps1 (the
      elevated reset `foundry-slot reseed --signout` runs when the slot changes users: the
      account disabled, logged off, given a new password the router keeps, Roblox's sign-in
      and AutoSave files removed, enabled again) and locks the lane store, the game copies and
      the game mirrors against it (a deny read entry; the reset removes the old owner's mirrors
      and locks the lane store and the game copies again; a mirror a reseed makes later serves
      the slot's current owner and has no deny). The slot's
      owner signs in to it by Remote Desktop: it must be in Remote Desktop Users (a warning
      says so when it is not).
  Without it the slot holds lanes but runs no Studio gate (a run before with it is undone: its
  task goes). Every run makes C:\Foundry writable only by administrators (elevated) and
  SYSTEM, owned by administrators; other accounts read, and the lanes account writes only its
  folders (below).

  -LanesUser <account> (v0.181.347, D60; required): the third, non-admin Windows account that
  runs the lanes, Rojo and the gate's pipeline (the game copy's tools), so none of them runs as
  this (admin, upkeep) account. Make it yourself (a standard account, not the Studio account)
  and sign in to it once. This installer then:
    - allows the workstation keys for that account in C:\ProgramData\ssh\foundry_lanes_keys
      (administrators and SYSTEM only), which sshd_config names for it alone (a Match block;
      the task "Foundry slot keys" keeps it in step), so the coordinator logs in as it for the
      lanes and the gate's checkout and pipeline; its own ~\.ssh is never read;
    - lets it write only C:\Foundry\lanes, C:\Foundry\studio-slot\work (the game copies) and
      C:\Foundry\studio-slot\state (the checkout's marks), add, replace and remove files (no
      folder) in C:\Foundry\secrets, and read the slot key; trusts C:\Foundry's git folders in its
      ~\.gitconfig (safe.directory C:/Foundry/*: Git 2.46 or newer); refuses a link under
      those folders;
    - installs Kilo and OpenCode in C:\Foundry\npm (every account reads them);
    - writes its Foundry Client settings (in its profile) and starts that client at boot,
      without a sign-in and without administrator rights (task "Foundry lanes client"); this
      account runs no Foundry Client any more (its sign-in entry is removed);
    - names it in slot.env (LANES_USER) and tells the router (lanes_user).
  This installer (elevated) never reads or writes that account's profile, nor the Studio
  account's: their client settings are written by a one-shot task run as that account.
  The router gives a Windows slot with no lanes account no work at all.

  Re-running is safe: what exists is kept; a code re-enrolls (a fresh key, and the running
  client is restarted so it keeps no revoked key). -Reenrol asks for a code even when enrolled.
  Native Roblox Studio is installed and signed in by you (Roblox's own installer); phase b
  does not use Studio on a slot.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File slot.ps1 -Router http://192.168.0.10:11435
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File slot.ps1 -Router https://192.168.0.10:11436 -Fingerprint AB:CD:...
#>
[CmdletBinding()]
param(
    [string]$Router = "",
    [string]$CodeFile = "",            # a file holding the enrollment code (non-interactive)
    [string]$Fingerprint = "",         # an https router's certificate SHA-256 (self-signed)
    [string]$Root = "C:\Foundry",
    [string]$Repo = "https://github.com/Vipast82/foundry-router.git",
    [switch]$Repair,                   # no code: repair / upgrade with this slot's enrolment
    [switch]$Reenrol,                  # ask for a code even on an enrolled slot
    [switch]$SkipTools,
    [switch]$NoStart,
    [switch]$Matched,                  # set when the router's own copy of this script runs
    [string]$StudioUser = "",          # v0.181.345 (D59): the non-admin account that runs Studio
    [string]$LanesUser = "",           # v0.181.347 (D60): the non-admin account that runs the lanes
    [switch]$InstallAnyway             # v0.181.349 (D49 W4): go on below the recommended specs
)
$ErrorActionPreference = "Stop"
$Utf8 = New-Object System.Text.UTF8Encoding($false)      # no BOM: tomllib and git read these

function Say([string]$t) { Write-Host "`n== $t" -ForegroundColor White }
function Ok([string]$t) { Write-Host "   OK  $t" -ForegroundColor Green }
function Warn([string]$t) { Write-Host "   !   $t" -ForegroundColor Yellow }
function Die([string]$t) { Write-Host "`nX $t" -ForegroundColor Red; exit 1 }
# every native command is checked: a failed git / pip / npm / icacls never passes unnoticed
function Test-Exit([string]$What, [switch]$Soft) {
    if ($LASTEXITCODE -ne 0) {
        if ($Soft) { Warn "$What (exit $LASTEXITCODE)" } else { Die "$What failed (exit $LASTEXITCODE)" }
    }
}
function Write-Private([string]$Path, [string]$Text, [string]$Also = "", [string]$AlsoRights = "R") {
    # a file only this user (and SYSTEM) can read; the value never goes to the console.
    # v0.181.347 (D60): -Also <SID>: and that account (the lanes account), with -AlsoRights;
    # a link (junction or symbolic link) at the path is refused, never written through
    $dir = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    foreach ($x in $dir, $Path) {
        if ((Test-Path $x) -and ([IO.File]::GetAttributes($x) -band [IO.FileAttributes]::ReparsePoint)) {
            Die "$x is a link (junction or symbolic link): remove it, then run this again"
        }
    }
    [IO.File]::WriteAllText($Path, $Text, $Utf8)
    $grants = @("$($env:USERNAME):(R,W)", "SYSTEM:(F)")
    if ($Also) { $grants += "*${Also}:($AlsoRights)" }
    & icacls $Path /inheritance:r /grant:r @grants | Out-Null
    Test-Exit "icacls $Path"
}
function Lock-Folder([string]$Path) {
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    & icacls $Path /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" "SYSTEM:(OI)(CI)F" | Out-Null
    Test-Exit "icacls $Path"
}
function Get-StudioAccount([string]$Name, [string]$Opt = "-StudioUser") {
    # v0.181.345 (D59): an existing local account, not an administrator and not this one, that
    # has signed in once (its profile holds Studio and the client's settings). v0.181.347 (D60):
    # the lanes account (-LanesUser) is checked the same way
    $what = if ($Opt -eq "-LanesUser") { "the lanes run in a third account (D60)" } else { "Studio runs in a second account (D59)" }
    $make = if ($Opt -eq "-LanesUser") { "sign in to it once" } else { "sign in to it once, install Roblox Studio there and sign in to Roblox" }
    if ($Name -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$') { Die "${Opt}: '$Name' is not a local account name" }
    $u = Get-LocalUser -Name $Name -ErrorAction SilentlyContinue
    if (-not $u) { Die "${Opt}: there is no local account '$Name'. Make it (a standard account, not an administrator), $make, then run this again" }
    $sid = $u.SID.Value
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $me = $id.User.Value
    if ($sid -eq $me) { Die "${Opt}: '$Name' is the account running this installer (the upkeep account); $what" }
    # read the group's members by SID; a read that fails refuses (Get-LocalGroupMember fails on a
    # group holding an orphaned SID: then the members' SIDs are read through ADSI)
    $admins = $null
    try { $admins = @(Get-LocalGroupMember -SID "S-1-5-32-544" -ErrorAction Stop | ForEach-Object { $_.SID.Value }) } catch {
        try {
            $gname = (New-Object Security.Principal.SecurityIdentifier "S-1-5-32-544").Translate([Security.Principal.NTAccount]).Value.Split("\")[-1]
            $admins = @(([ADSI]"WinNT://./$gname,group").psbase.Invoke("Members") | ForEach-Object {
                $b = $_.GetType().InvokeMember("objectSid", "GetProperty", $null, $_, $null)
                (New-Object Security.Principal.SecurityIdentifier($b, 0)).Value })
        } catch { $admins = $null }
    }
    if ($null -eq $admins) { Die "${Opt}: could not read the Administrators group to check '$Name' is not in it" }
    if ($admins -contains $sid) { Die "${Opt}: '$Name' is an administrator; $what as a standard account. Take it out of Administrators first" }
    $prof = Get-CimInstance Win32_UserProfile | Where-Object { $_.SID -eq $sid } | Select-Object -First 1
    if (-not $prof -or -not $prof.LocalPath -or -not (Test-Path $prof.LocalPath)) {
        Die "${Opt}: '$Name' has not signed in yet (no profile). $($make.Substring(0,1).ToUpper() + $make.Substring(1)), then run this again"
    }
    @{ Name = $Name; Sid = $sid; Me = $me; MeName = $id.Name; Profile = $prof.LocalPath; Full = "$env:COMPUTERNAME\$Name" }
}
function Read-SlotPlace {
    # the slot's place from its router settings (slot-secrets wrote ~\.config\foundry-slot\slot.env)
    $f = Join-Path $HOME ".config\foundry-slot\slot.env"
    $out = @{ place = 0; universe = 0; never = @() }
    if (-not (Test-Path $f)) { return $out }
    foreach ($line in (Get-Content -Encoding UTF8 $f)) {
        if ($line -match '^STUDIO_OPEN=.*placeId:(\d{1,16})') { $out.place = [int64]$Matches[1] }
        if ($line -match '^STUDIO_OPEN=.*universeId:(\d{1,16})') { $out.universe = [int64]$Matches[1] }
        if ($line -match "^ROJO_NEVER_PLACE_IDS='?([0-9 ]*)'?") {
            $out.never = @($Matches[1].Split(" ", [StringSplitOptions]::RemoveEmptyEntries) | ForEach-Object { [int64]$_ })
        }
    }
    $out
}
function Stop-SignInClient([string]$Venv, [string]$Sid = "") {
    # v0.181.345: the Foundry Client this account started at sign-in (its venv's python running
    # `-m foundry_client run`), with the servers it started (taskkill /T); then its port is free.
    # v0.181.347 (D60): -Sid: the one another account (the lanes account) runs
    $me = if ($Sid) { $Sid } else { [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
    $procs = @(Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and $_.CommandLine -match "-m foundry_client run" -and $_.ExecutablePath -and
        $_.ExecutablePath.StartsWith($Venv, [StringComparison]::OrdinalIgnoreCase) -and
        (Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid).Sid -eq $me })
    # none: nothing to wait for (another account's client may answer on the port)
    if ($procs.Count -eq 0) { return $false }
    foreach ($p in $procs) { & (Join-Path $env:SystemRoot "System32\taskkill.exe") /PID $p.ProcessId /T /F | Out-Null }
    for ($i = 0; $i -lt 30; $i++) {
        try { $null = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:47811/api/status" -ErrorAction Stop } catch {
            if (-not $_.Exception.Response) { return $true }
        }
        Start-Sleep -Seconds 1
    }
    Warn "the Foundry Client still answers on 127.0.0.1:47811: stop it (tray -> Quit), then run Start-ScheduledTask 'Foundry lanes client'"
    return $true
}
function Assert-NoReparse([string]$Path) {
    # v0.181.347 (D60): no link (junction or symbolic link) anywhere under a folder the lanes
    # account may change, so this installer's icacls and writes there never follow one into
    # another account's files (walked here: never through a link; \\?\ paths, so a deep wally
    # Packages tree is read too). A folder that account made and shut administrators out of is
    # theirs again first (never through a link: /L)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $full = [IO.Path]::GetFullPath($Path)
    if (-not $full.StartsWith("\\?\")) { $full = "\\?\" + $full }
    $todo = New-Object System.Collections.Generic.Stack[System.IO.DirectoryInfo]
    $todo.Push((New-Object System.IO.DirectoryInfo $full))
    while ($todo.Count -gt 0) {
        $d = $todo.Pop()
        $show = $d.FullName.Substring(4)
        if ($d.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Die "$show is a link (junction or symbolic link) in a folder the lanes account may change: remove it, then run this again"
        }
        try { $entries = $d.GetFileSystemInfos() } catch [System.UnauthorizedAccessException] {
            & icacls $show /setowner "*S-1-5-32-544" /L /C /Q | Out-Null
            Test-Exit "icacls $show /setowner" -Soft
            & icacls $show /grant "*S-1-5-32-544:(OI)(CI)F" /L /C /Q | Out-Null
            Test-Exit "icacls $show /grant" -Soft
            try { $entries = $d.GetFileSystemInfos() } catch {
                Die "$show cannot be read by administrators: take it back (icacls `"$show`" /setowner *S-1-5-32-544 /T /L), then run this again"
            }
        } catch {
            Die "$show cannot be read ($($_.Exception.Message)): fix or remove it, then run this again"
        }
        foreach ($e in $entries) {
            if ($e.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                Die "$($e.FullName.Substring(4)) is a link (junction or symbolic link) in a folder the lanes account may change: remove it, then run this again"
            }
            if ($e -is [IO.DirectoryInfo]) { $todo.Push($e) }
        }
    }
}
function Get-ForeignOwned([string]$Path, [string[]]$Trusted, [hashtable]$AlsoIn) {
    # v0.181.349: every item under $Path (\\?\ paths; a link is never followed) whose owner is not
    # in $Trusted (or, below a folder named in $AlsoIn, in its list too), as "path (why)". A link,
    # an owner that cannot be read and a folder that cannot be listed count too. At most 10, then
    # "... and more"
    $full = [IO.Path]::GetFullPath($Path).TrimEnd('\')
    if (-not $full.StartsWith("\\?\")) { $full = "\\?\" + $full }
    $also = @{}
    foreach ($k in $AlsoIn.Keys) { $also[[IO.Path]::GetFullPath($k).TrimEnd('\')] = @($AlsoIn[$k]) }
    $found = New-Object System.Collections.Generic.List[string]
    $todo = New-Object System.Collections.Generic.Stack[System.IO.FileSystemInfo]
    $todo.Push((New-Object System.IO.DirectoryInfo $full))
    while ($todo.Count -gt 0) {
        $e = $todo.Pop()
        $show = $e.FullName.Substring(4)
        $ok = $Trusted
        foreach ($k in $also.Keys) {
            if ($show -ieq $k -or $show.StartsWith($k + "\", [StringComparison]::OrdinalIgnoreCase)) { $ok = $ok + $also[$k] }
        }
        $why = ""
        if ($e.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            $why = "a link (junction or symbolic link)"
        } else {
            $o = ""
            foreach ($p in $e.FullName, $show) {
                try {
                    if ($e -is [IO.DirectoryInfo]) { $acl = [IO.Directory]::GetAccessControl($p, [Security.AccessControl.AccessControlSections]::Owner) }
                    else { $acl = [IO.File]::GetAccessControl($p, [Security.AccessControl.AccessControlSections]::Owner) }
                    $o = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
                    break
                } catch { $o = "" }
            }
            if (-not $o) { $why = "its owner cannot be read" }
            elseif ($ok -notcontains $o) {
                $who = try { (New-Object Security.Principal.SecurityIdentifier $o).Translate([Security.Principal.NTAccount]).Value } catch { $o }
                $why = "owned by $who"
            }
        }
        if (-not $why -and $e -is [IO.DirectoryInfo]) {
            try { foreach ($c in $e.GetFileSystemInfos()) { $todo.Push($c) } } catch { $why = "cannot be listed" }
        }
        if ($why) {
            if ($found.Count -ge 10) { $found.Add("... and more"); break }
            $found.Add("$show ($why)")
        }
    }
    return $found.ToArray()
}
function Lock-LanesFolder([string]$Path, [string]$Sid) {
    # v0.181.347 (D60): a folder whose files the lanes account may read, add, replace and remove
    # (a replace needs that), but where it makes no folder (so no junction); administrators and
    # SYSTEM own and change everything; nothing inherited; what is in it follows (an earlier
    # release's files written only for this account included). /L: a link is never followed
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    Assert-NoReparse $Path
    & icacls $Path /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null
    Test-Exit "icacls $Path /setowner"
    # two calls: a second /grant:r for the same account in one call would replace the first
    & icacls $Path /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" `
        "*${Sid}:(CI)(RD,X,RA,REA,RC,S,WD)" | Out-Null
    Test-Exit "icacls $Path"
    & icacls $Path /grant "*${Sid}:(OI)(IO)M" | Out-Null
    Test-Exit "icacls $Path (files)"
    if (Get-ChildItem -Force $Path) {
        & icacls (Join-Path $Path "*") /reset /T /L /C /Q | Out-Null
        Test-Exit "icacls $Path\* /reset"
    }
}
function Stop-SignInClientOf([string]$Venv, [string]$Sid) {
    # v0.181.347: another account's client (the Studio account's, on its own port) and the
    # servers it started; $true when one ran
    $procs = @(Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and $_.CommandLine -match "-m foundry_client run" -and $_.ExecutablePath -and
        $_.ExecutablePath.StartsWith($Venv, [StringComparison]::OrdinalIgnoreCase) -and
        (Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid).Sid -eq $Sid })
    foreach ($p in $procs) { & (Join-Path $env:SystemRoot "System32\taskkill.exe") /PID $p.ProcessId /T /F | Out-Null }
    return ($procs.Count -gt 0)
}
function Test-Reader([string]$File, [string]$Sid) {
    # v0.181.347 (D60): the account may read the file (an allow entry of its own on it)
    try {
        foreach ($r in (Get-Acl -LiteralPath $File).Access) {
            $s = try { $r.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { "" }
            if ($s -eq $Sid -and $r.AccessControlType -eq "Allow" -and
                ($r.FileSystemRights -band [Security.AccessControl.FileSystemRights]::ReadData)) { return $true }
        }
    } catch { }
    return $false
}
function Invoke-AsAccount([hashtable]$Acct, [string[]]$PyArgs, [string]$Exe = "") {
    # v0.181.347 (D60): the venv's python with $PyArgs, run as that account (a one-shot task,
    # S4U, not elevated), so this elevated installer never reads or writes in a profile that
    # account controls ($Exe in place of python when given). Its exit code; -1 when it did not
    # run within 5 minutes; 2147483648 or more when Task Scheduler could not start it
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
function Write-AccountSettings([hashtable]$Acct, [hashtable]$Settings, [string[]]$Force = @()) {
    # v0.181.347 (D60): `foundry_client workstation settings` for that account's own client.toml,
    # run as that account; the settings (no secret) in a file every account reads. $true when
    # its client.toml changed
    $dir = Join-Path $slotDir "setup"
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $f = Join-Path $dir "$($Acct.Name)-client-settings.json"
    [IO.File]::WriteAllText($f, ($Settings | ConvertTo-Json -Depth 6), $Utf8)
    $a = @("-m", "foundry_client", "workstation", "settings", "--settings", $f, "--report-change")
    foreach ($k in $Force) { $a += @("--force", $k) }
    $rc = Invoke-AsAccount $Acct $a
    Remove-Item -Force $f -ErrorAction SilentlyContinue
    if ($rc -eq -1 -or $rc -ge 2147483648) { Die "writing $($Acct.Name)'s client settings did not run$(if ($rc -ge 2147483648) { ' (0x{0:X8})' -f $rc }) (Task Scheduler needs 'Log on as a batch job' for $($Acct.Name): Local Security Policy)" }
    if ($rc -ne 0 -and $rc -ne 10) { Die "writing $($Acct.Name)'s client settings failed (exit $rc; run 'python -m foundry_client workstation settings' as $($Acct.Name) to see why)" }
    return ($rc -eq 10)
}
function Test-SlotIdle {
    # v0.181.347: $true when foundry-slot says nothing uses the slot, $false when busy, $null
    # when this slot has no foundry-slot (installed before v0.181.346)
    $fs = (Join-Path $Root "bin\foundry-slot").Replace("\", "/")
    if (-not (Test-Path $fs)) { return $null }
    & $bash -lc "'$fs' idle" | Out-Null
    $ok = ($LASTEXITCODE -eq 0)
    $global:LASTEXITCODE = 0
    return $ok
}
function New-Password {
    # 24 bytes from the OS's cryptographic generator (never Get-Random)
    $b = New-Object byte[] 24
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($b) } finally { $rng.Dispose() }
    [Convert]::ToBase64String($b).TrimEnd("=").Replace("+", "-").Replace("/", "_")
}
function Read-Pins([string]$Path, [hashtable]$Into) {
    if (-not (Test-Path $Path)) { return }
    foreach ($ln in [IO.File]::ReadAllLines($Path)) {
        if ($ln -match "^([A-Z0-9_]+)=(.*)$") { $Into[$Matches[1]] = $Matches[2].Trim() }
    }
}
function Get-ExactTag([string]$Dir) {
    # the tag the checkout is at ("" when none); git's "no tag" message is not an error here
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { $t = & git -C $Dir describe --tags --exact-match 2>$null } finally { $ErrorActionPreference = $old }
    $global:LASTEXITCODE = 0
    return [string]$t
}
function Get-NodeZipSha256([string]$Version, [string]$Zip) {
    # the zip's SHA-256: NODE_WINDOWS_SHA256 when install\pins.env has it, else the line for the
    # zip in nodejs.org's SHASUMS256.txt of that release (NODE_SHA256 is the Linux tarball's)
    if ($Pins.NODE_WINDOWS_SHA256) { return ([string]$Pins.NODE_WINDOWS_SHA256).ToLower() }
    try {
        $sums = (Invoke-WebRequest -UseBasicParsing "https://nodejs.org/dist/v$Version/SHASUMS256.txt").Content
    } catch { return "" }
    foreach ($ln in ($sums -split "`n")) {
        if ($ln -match "^([0-9a-fA-F]{64})\s+\*?$([regex]::Escape($Zip))\s*$") { return $Matches[1].ToLower() }
    }
    return ""
}
function Install-Node([string]$Version) {
    # Node $Version from nodejs.org (the win-x64 zip into Program Files\nodejs, on the machine
    # PATH). A Node 22 already there is kept; another major version stops here (overwriting an
    # installed Node 24 or 26 would break it): uninstall it first.
    $have = ""
    if (Get-Command node -ErrorAction SilentlyContinue) { $have = ([string](& node --version)).Trim().TrimStart("v") }
    if ($have -eq $Version) { return }
    $major = $Version.Split(".")[0]
    if ($have) {
        if ($have.Split(".")[0] -eq $major) { Warn "Node $have is installed, not ${Version}: keeping it (Node $major)"; return }
        Die "Node $have is installed; this slot needs Node $Version (Node $major). Uninstall Node $have first (Settings, Apps), then run this again"
    }
    $zip = "node-v$Version-win-x64.zip"
    $want = Get-NodeZipSha256 $Version $zip
    if ($want -notmatch "^[0-9a-f]{64}$") { Die "no SHA-256 for $zip (nodejs.org's SHASUMS256.txt could not be read): nothing installed" }
    $tmp = Join-Path $env:TEMP ("foundry-node-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force $tmp | Out-Null
    try {
        $file = Join-Path $tmp $zip
        Invoke-WebRequest -UseBasicParsing -OutFile $file "https://nodejs.org/dist/v$Version/$zip"
        $got = (Get-FileHash -Algorithm SHA256 $file).Hash.ToLower()
        if ($got -ne $want) { Die "$zip has SHA-256 $got, not ${want}: nothing installed" }
        Expand-Archive -Path $file -DestinationPath $tmp -Force
        $dest = Join-Path $env:ProgramFiles "nodejs"
        New-Item -ItemType Directory -Force $dest | Out-Null
        Copy-Item -Path (Join-Path $tmp "node-v$Version-win-x64\*") -Destination $dest -Recurse -Force
        $mp = [Environment]::GetEnvironmentVariable("Path", "Machine")
        if (($mp -split ";") -notcontains $dest) {
            [Environment]::SetEnvironmentVariable("Path", ($mp.TrimEnd(";") + ";" + $dest), "Machine")
        }
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                    [Environment]::GetEnvironmentVariable("Path", "User")
        Ok "Node $Version from nodejs.org (SHA-256 checked) in $dest"
    } finally { Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue }
}
function Get-GameName([string]$Project) {
    # the game mirror's name (foundry_coordinator/slots.py game_repo_name)
    if (-not $Project -or $Project -ieq "animaluprising") { return "AnimalUprising" }
    return $Project
}

# The pins: install\pins.env is the one list (tests/test_junction_install.py keeps these equal
# to it); a pins.env beside this script, then the release's own, is read over them.
$Pins = @{
    NODE_VERSION = "22.21.0"
    KILO_VERSION = "7.8.40"
    KILO_INTEGRITY = "sha512-7Q2tfZfJoqrW2VcN7SdRTEO76z/n1qJYEtJKP5s4jH66YX5/ovp5e2v72JTgPBk0Hk0hyAVI8PAWrV+gMfgOVQ=="
    OPENCODE_VERSION = "2.5.1"
    OPENCODE_INTEGRITY = "sha512-vUWsKoDm+5NhctiJazpIweiMuGL0qRq/i5L7Q+/JZfYK0GOv1TFG63FlkSfbd2/gnM8F9CennMkUQ/aDo8XaMw=="
    PYTHON_WINDOWS_VERSION = "3.12.10"
}
Read-Pins (Join-Path $PSScriptRoot "pins.env") $Pins

# the router calls (enroll, repair, ready, health) in Python, as the Linux installers make
# them: an https router is pinned to -Fingerprint (PowerShell 5.1 cannot pin a self-signed
# certificate). Values never printed.
$Helper = @'
import hashlib, http.client, json, os, socket, ssl, sys, urllib.parse
def conn(router, fp):
    u = urllib.parse.urlsplit(router)
    if u.scheme != "https":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30), ""
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
    c.connect()
    got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper()
    got = ":".join(got[i:i + 2] for i in range(0, len(got), 2))
    if fp and fp.replace(":", "").upper() != got.replace(":", ""):
        sys.exit(f"X the router's certificate is {got}, not the one expected: stopped")
    if not fp:
        print(f"   router certificate SHA-256: {got}")
        if input("   Same as Access -> Secrets -> Transport shows? [y/N] ").strip().lower() != "y":
            sys.exit("X stopped: certificate not confirmed")
    return c, got
def call(c, method, path, body=None, key=""):
    h = {"Content-Type": "application/json", "User-Agent": "foundry-slot-installer-win/1"}
    if key:
        h["Authorization"] = "Bearer " + key
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse(); raw = r.read()
    try:
        return r.status, json.loads(raw or b"{}")
    except ValueError:
        return r.status, {}
def why(st, d):
    e = d.get("error") or {}
    return (e.get("message") if isinstance(e, dict) else str(e)) or f"HTTP {st}"
cmd = sys.argv[1]
router, fp, out = os.environ.get("ROUTER", ""), os.environ.get("FINGERPRINT", ""), os.environ.get("OUT", "")
if cmd == "health":
    try:
        c, _ = conn(router, fp or "x" if router.startswith("https") else "")
        st, d = call(c, "GET", "/health")
        print(d.get("version") or "")
    except (OSError, SystemExit):
        print("")
elif cmd in ("enroll", "repair"):
    try:
        c, pinned = conn(router, fp)
        if cmd == "enroll":
            st, d = call(c, "POST", "/v1/foundry/enroll",
                         {"code": os.environ["CODE"], "hostname": socket.gethostname()})
        else:
            key = open(os.environ["KEYFILE"], encoding="utf-8").read().strip()
            st, d = call(c, "GET", "/v1/foundry/secrets/enrollment", key=key)
            key = None
    except OSError as e:
        sys.exit(f"X cannot reach the router at {router} ({e})")
    if st != 200:
        sys.exit(("X the router refused the code: " if cmd == "enroll" else
                  "X the router refused this slot's key (revoked? run again with a New code): ")
                 + why(st, d))
    if d.get("kind") != "slot":
        sys.exit("X this code is for a workstation: run install\\workstation.ps1")
    d["router"], d["tls_pinned"] = router, pinned
    with open(out, "w", encoding="utf-8") as f:
        json.dump(d, f)
    print(f"   OK  {'enrolled' if cmd == 'enroll' else 'enrolment read again'} as {d['machine']} "
          f"({d['project']}/{d['slot']}); router v{d['router_version']}")
elif cmd == "get":
    d = json.load(open(out, encoding="utf-8"))
    for k in sys.argv[2].split("."):
        d = d.get(k) if isinstance(d, dict) else None
    print(json.dumps(d) if isinstance(d, (list, dict)) else ("" if d is None else d))
elif cmd == "specs-file":
    # v0.181.349 (D49 W4): the router's recommended-spec values (its enrolment answer) for the
    # spec check; none given: nothing written (the module's defaults, or the values kept before)
    d = json.load(open(out, encoding="utf-8"))
    sp = d.get("specs")
    if isinstance(sp, dict) and sp:
        tmp = f"{sys.argv[2]}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(sp, f)
            os.replace(tmp, sys.argv[2])
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        print("saved")
elif cmd == "write-key":
    d = json.load(open(out, encoding="utf-8"))
    with open(sys.argv[2], "w", encoding="utf-8") as f:
        f.write(d["key"])
elif cmd == "ready":
    key = open(os.environ["KEYFILE"], encoding="utf-8").read().strip()
    try:
        c, _ = conn(router, fp or "x" if router.startswith("https") else "")
        st, d = call(c, "POST", "/v1/foundry/secrets/ready",
                     body={"studio_gate": os.environ.get("STUDIO_GATE") == "1",
                           # v0.181.347 (D60): the non-admin account the lanes run as
                           "lanes_user": os.environ.get("LANES_USER", "")}, key=key)
    except OSError as e:
        sys.exit(f"cannot reach the router ({e})")
    if st != 200:
        sys.exit(why(st, d))
    if d.get("note"):
        print(f"   !!  {d['note']}")
'@

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
         ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Die "run this as an administrator (it installs the OpenSSH server)" }

Write-Host "`nFoundry Studio slot installer (Windows, lanes)" -ForegroundColor White
$studio = $null
if ($StudioUser) { $studio = Get-StudioAccount $StudioUser }     # before anything changes
if ($studio) {
    # v0.181.348 (D61): the slot's owner signs in to the Studio account by Remote Desktop
    $rdp = $null
    try { $rdp = @(Get-LocalGroupMember -SID "S-1-5-32-555" -ErrorAction Stop | ForEach-Object { $_.SID.Value }) } catch { $rdp = $null }
    if ($null -eq $rdp) {
        Warn "could not read Remote Desktop Users: check $StudioUser is in it (the slot's owner signs in to it by Remote Desktop)"
    } elseif ($rdp -notcontains $studio.Sid) {
        Warn "$StudioUser is not directly in Remote Desktop Users: the slot's owner signs in to it by Remote Desktop (add it: net localgroup `"Remote Desktop Users`" $StudioUser /add; a group it is in, or a right given by policy, may already let it)"
    }
}
$studioStopped = $false
# v0.181.343 (D49 W1): the coordinator reaches a Windows slot at C:\Foundry (slots.py
# WINDOWS_HOST_ROOT, its slot.env and slot-proc); another root would leave it guarding the
# wrong project and every busy check saying busy
if ($Root.Replace('/', '\').TrimEnd('\') -ne "C:\Foundry") {
    Die "-Root: a Windows slot lives in C:\Foundry (the coordinator looks for it there); another folder is not supported yet"
}
$slotDir = Join-Path $Root "studio-slot"
$keyFile = Join-Path $slotDir "slot-key.txt"
$slotJson = Join-Path $slotDir "slot.json"           # router, fingerprint, slot (no secret)
$cfgDir = Join-Path $env:APPDATA "FoundryClient"
$enrolled = (Test-Path $keyFile) -and -not $Reenrol
$known = @{}
if (Test-Path $slotJson) { (Get-Content -Raw -Encoding UTF8 $slotJson | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $known[$_.Name] = $_.Value } }
if (-not $Router -and $known.router) { $Router = [string]$known.router }
if (-not $Router -and (Test-Path (Join-Path $cfgDir "client.toml"))) {
    # a slot installed before slot.json: its client.toml names the router
    $m = Select-String -Path (Join-Path $cfgDir "client.toml") -Pattern '^backend_url\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($m) { $Router = $m.Matches[0].Groups[1].Value }
}
if (-not $Fingerprint -and $known.fingerprint) { $Fingerprint = [string]$known.fingerprint }
if (-not $Router) { $Router = Read-Host "Foundry router address (e.g. http://192.168.0.10:11435)" }
if (-not $Router) { Die "no router address (-Router http://<router>:11435)" }
$Router = $Router.TrimEnd("/")
if ($Router -notmatch "^https?://") { $Router = "http://$Router" }
if ($Repair -and -not (Test-Path $keyFile)) { Die "-Repair: this machine has no slot key yet (run it with a code)" }
# v0.181.347 (D60): the lanes account, required (a re-run takes the one named before); checked
# before anything changes
if (-not $LanesUser -and $known.lanes_user) { $LanesUser = [string]$known.lanes_user }
if (-not $LanesUser) { Die "-LanesUser <account>: the non-admin Windows account the lanes and the gate's pipeline run as is required (D60). Make a standard account, sign in to it once, then run this again with -LanesUser <it>" }
$lanesAcct = Get-StudioAccount $LanesUser "-LanesUser"
if ($studio -and $studio.Sid -eq $lanesAcct.Sid) { Die "-LanesUser: '$LanesUser' is the Studio account; the lanes run in a third account (D60)" }
# a lanes account named before and changed now loses what it was given here (below); slot.json
# keeps its name (lanes_user_prev) until that is done, so a run stopped on the way does it later
$prevLanes = ""
if ($known.lanes_user_prev) { $prevLanes = [string]$known.lanes_user_prev }
elseif ($known.lanes_user -and [string]$known.lanes_user -ne $LanesUser) { $prevLanes = [string]$known.lanes_user }
if ($prevLanes -eq $LanesUser) { $prevLanes = "" }
$oldLanesSid = ""
if ($prevLanes) {
    try { $oldLanesSid = (New-Object Security.Principal.NTAccount($env:COMPUTERNAME, $prevLanes)).Translate([Security.Principal.SecurityIdentifier]).Value } catch { $oldLanesSid = "" }
}

# ---------------------------------------------------------------------------------- 1. tools
Say "1/8 tools"
if (-not $SkipTools) {
    # winget pins a version where the package takes one (Git for Windows: its current release).
    # Node is not winget's: its Node LTS package moved past 22.x and no longer resolves 22.21.0
    # (v0.181.300); it comes from nodejs.org below, at NODE_VERSION, checked by SHA-256.
    foreach ($w in @(@("Git.Git", ""),
                     @("Python.Python.3.12", $Pins.PYTHON_WINDOWS_VERSION))) {
        $wargs = @("install", "--id", $w[0], "-e", "--silent", "--accept-package-agreements",
                   "--accept-source-agreements", "--scope", "machine")
        if ($w[1]) { $wargs += @("--version", $w[1]) }
        & winget @wargs | Out-Null
        # winget answers non-zero when the package is already there: the checks below decide
        Test-Exit "winget install $($w[0])" -Soft
    }
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
    Install-Node $Pins.NODE_VERSION
}
foreach ($t in @("git", "node", "npm", "py")) {
    if (-not (Get-Command $t -ErrorAction SilentlyContinue)) { Die "$t was not found after the install" }
}
Ok "git, node $(& node --version), python"

$work = Join-Path $env:TEMP ("foundry-slot-" + [guid]::NewGuid().ToString("N"))
Lock-Folder $work
$api = Join-Path $work "api.py"
[IO.File]::WriteAllText($api, $Helper, $Utf8)
$answer = Join-Path $work "enroll.json"
function Invoke-Helper([string[]]$HelperArgs) {
    $env:ROUTER = $Router; $env:FINGERPRINT = $Fingerprint; $env:OUT = $answer
    $out = & py -3.12 $api @HelperArgs
    $code = $LASTEXITCODE
    Remove-Item Env:ROUTER, Env:FINGERPRINT, Env:OUT -ErrorAction SilentlyContinue
    $global:LASTEXITCODE = $code
    return $out
}

try {
    # this installer must match the router's release (as setup-host.sh): the router's own copy
    # runs instead, before a code is asked for (a code works once)
    if (-not $Matched) {
        $rv = [string](Invoke-Helper @("health"))
        if ($rv) {
            $new = Join-Path $work "slot.ps1"
            try {
                Invoke-WebRequest -UseBasicParsing -OutFile $new `
                    "https://raw.githubusercontent.com/Vipast82/foundry-router/v$rv/install/slot.ps1"
                try { Invoke-WebRequest -UseBasicParsing -OutFile (Join-Path $work "pins.env") `
                    "https://raw.githubusercontent.com/Vipast82/foundry-router/v$rv/install/pins.env" } catch { }
                if ((Get-FileHash $new).Hash -ne (Get-FileHash $PSCommandPath).Hash) {
                    Write-Host "   this installer is not the router's (v$rv): running v$rv's installer"
                    $params = @{} + $PSBoundParameters
                    $params["Router"] = $Router
                    $params["Matched"] = $true
                    & $new @params
                    exit $LASTEXITCODE
                }
            } catch { Warn "could not fetch the router's installer v$rv ($($_.Exception.Message)): carrying on with this one" }
        }
    }

    # ------------------------------------------------------------------- C:\Foundry, locked first
    # v0.181.349: C:\Foundry is locked as soon as it is made or found, before the enrolment
    # writes in it and before the spec check (2b) runs anything. Until step 5 it inherited C:\'s
    # Authenticated Users: Modify, so a run stopped on the way (2b stops a new slot below the
    # minimum) left it writable by every account. The same commands as step 5's for the root
    # (step 5 applies them again and adds the lanes and Studio grants below it)
    # The order: the link checks, then the root's DACL (no other account writes in it from
    # here), then the owners (root always; every item without the mark), then /setowner
    $rootFound = Test-Path -LiteralPath $Root
    if ($rootFound -and ([IO.File]::GetAttributes($Root) -band [IO.FileAttributes]::ReparsePoint)) {
        Die "$Root is a link (junction or symbolic link): remove it, then run this again"
    }
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
    foreach ($d in (Join-Path $Root "lanes"), (Join-Path $Root "secrets"),
                   (Join-Path $slotDir "work"), (Join-Path $slotDir "state")) { Assert-NoReparse $d }
    # first the DACL, on the root only (no /T; a DACL change keeps every owner, so the walk below
    # still sees who made what): no inherited entry from C:\ (Authenticated Users: Modify), so
    # no other account makes anything in C:\Foundry between the owner check and the /setowner
    & icacls $Root /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" `
        "*S-1-5-32-545:(OI)(CI)RX" /L | Out-Null
    Test-Exit "icacls $Root"
    # /grant:r replaces only the named accounts' entries: an entry another account set on the
    # root itself (it made C:\Foundry before the first run) goes too
    $rootAllowed = @("S-1-5-32-544", "S-1-5-18", "S-1-5-32-545")
    $rootOther = @((Get-Acl -LiteralPath $Root).GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]) |
                   ForEach-Object { $_.IdentityReference.Value } | Where-Object { $rootAllowed -notcontains $_ } | Select-Object -Unique)
    foreach ($otherSid in $rootOther) {
        & icacls $Root /remove "*$otherSid" /L /C /Q | Out-Null
        Test-Exit "icacls $Root /remove $otherSid"
        Warn "$Root had an entry of its own for ${otherSid}: removed"
    }
    $rootOwner = ""
    try { $rootOwner = (Get-Acl -LiteralPath $Root).GetOwner([Security.Principal.SecurityIdentifier]).Value } catch { $rootOwner = "" }
    # the last run that went to the end (it locked C:\Foundry too); in HKLM, which only
    # administrators write, never in C:\Foundry: until one did, nothing found in C:\Foundry is run.
    # The mark holds C:\Foundry's creation time too (RootCreated, UTC ticks): it counts only for
    # the same folder, found here (not made just now) and owned by administrators or SYSTEM. A
    # C:\Foundry removed and made again (by another account) has no mark
    $doneKey = "HKLM:\SOFTWARE\Foundry\StudioSlot"
    $lastComplete = ""
    try { $lastComplete = [string](Get-ItemProperty -LiteralPath $doneKey -Name CompleteRun -ErrorAction Stop).CompleteRun } catch { $lastComplete = "" }
    if ($lastComplete) {
        $markCreated = ""
        try { $markCreated = [string](Get-ItemProperty -LiteralPath $doneKey -Name RootCreated -ErrorAction Stop).RootCreated } catch { $markCreated = "" }
        $rootCreated = ""
        try { $rootCreated = [string](Get-Item -LiteralPath $Root -Force -ErrorAction Stop).CreationTimeUtc.Ticks } catch { $rootCreated = "" }
        if (-not ($rootFound -and $markCreated -and $rootCreated -and ($markCreated -eq $rootCreated) -and
                  (@("S-1-5-32-544", "S-1-5-18") -contains $rootOwner))) {
            Warn "the mark of a complete run in $doneKey is not for this $Root (made again since, or not administrators'): its owners are checked as on a first run"
            $lastComplete = ""
        }
    }
    # the root's own owner, always (also when C:\Foundry is empty): administrators, SYSTEM,
    # TrustedInstaller or this account
    $trusted = @("S-1-5-32-544", "S-1-5-18",
                 "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464", $lanesAcct.Me)
    if ($trusted -notcontains $rootOwner) {
        $who = if ($rootOwner) { try { (New-Object Security.Principal.SecurityIdentifier $rootOwner).Translate([Security.Principal.NTAccount]).Value } catch { $rootOwner } } else { "an owner that cannot be read" }
        Die "$Root itself is owned by $who, so another account made it before a run of this installer went to the end here. Check it, remove $Root (or move it aside) and run this again (removing it removes the slot's enrolment too: then use a new code)"
    }
    if (-not $lastComplete) {
        # v0.181.349: no run went to the end here yet, so C:\Foundry may hold what another
        # account made while it was open (C:\ lets any account make folders): an app\.git (its
        # hooks, core.fsmonitor), a venv python, the mirrors or studio-slot\foundry, which step 4
        # and 5 reuse as the elevated admin. Before the /setowner below hides who made them,
        # every item is checked (\\?\ paths, never through a link): its owner must be
        # administrators, SYSTEM, TrustedInstaller or this account; below lanes, secrets,
        # studio-slot\work and studio-slot\state also the lanes account -LanesUser names; below
        # studio-slot\relay also the Studio account -StudioUser names (never an account read from
        # slot.json, which any account could have written here). A link anywhere counts too. A
        # slot installed before v0.181.349 passes (step 5 made every item administrators' on each
        # run, and since then only these accounts wrote there); it gets the mark at the end of
        # this run. The root's own owner was checked above, also for an empty C:\Foundry
        $rootUsed = $true
        try { $rootUsed = (@(Get-ChildItem -Force -LiteralPath $Root -ErrorAction Stop).Count -gt 0) } catch { $rootUsed = $true }
        if ($rootUsed) {
            $alsoIn = @{}
            if ($PSBoundParameters.ContainsKey("LanesUser")) {
                foreach ($d in (Join-Path $Root "lanes"), (Join-Path $Root "secrets"),
                               (Join-Path $slotDir "work"), (Join-Path $slotDir "state")) { $alsoIn[$d] = @($lanesAcct.Sid) }
            }
            if ($studio) { $alsoIn[(Join-Path $slotDir "relay")] = @($studio.Sid) }
            $foreign = @(Get-ForeignOwned $Root $trusted $alsoIn)
            if ($foreign.Count -gt 0) {
                Die "$Root holds items another account made before a run of this installer went to the end here: $($foreign -join '; '). Check them, remove $Root (or move it aside) and run this again (removing it removes the slot's enrolment too: then use a new code). Items of the lanes and Studio accounts in their own folders pass when -LanesUser and -StudioUser name them"
            }
        }
        & icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null
        Test-Exit "icacls $Root /setowner"
    } else {
        # a run went to the end: step 5 makes everything administrators' again (/T); here only
        # the root, so the tree is not walked twice
        & icacls $Root /setowner "*S-1-5-32-544" /L /C /Q | Out-Null
        Test-Exit "icacls $Root /setowner"
    }
    Ok "$Root locked (administrators and SYSTEM write, other accounts read)"

    # ------------------------------------------------------------------------------ 2. enroll
    $keysChanged = $false
    if ($Repair -or ($enrolled -and -not $CodeFile)) {
        $code = ""
        if (-not $Repair) {
            $s = Read-Host "Enrollment code to re-enrol, or Enter to repair / upgrade this slot" -AsSecureString
            $code = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
                [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
        }
    } elseif ($CodeFile) {
        $code = (Get-Content -Raw -Encoding UTF8 $CodeFile).Trim()
    } else {
        $s = Read-Host "One-time code from Access -> Machines (FNDR-XXXX-XXXX-XXXX)" -AsSecureString
        $code = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
            [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
    }
    if ($code) {
        Say "2/8 enrollment"
        $env:CODE = $code
        Invoke-Helper @("enroll")
        $rc = $LASTEXITCODE
        Remove-Item Env:CODE -ErrorAction SilentlyContinue
        $code = $null
        if ($rc -ne 0) { Die "enrollment refused (a code works once; make a New code)" }
        New-Item -ItemType Directory -Force -Path $slotDir | Out-Null
        $tmpKey = Join-Path $work "key.txt"
        Invoke-Helper @("write-key", $tmpKey) | Out-Null
        Test-Exit "saving the slot key"
        Write-Private $keyFile ([IO.File]::ReadAllText($tmpKey).Trim())
        Remove-Item -Force $tmpKey
        $keysChanged = $true
    } elseif (Test-Path $keyFile) {
        Say "2/8 repairing / upgrading with this slot's enrolment (no code)"
        $env:KEYFILE = $keyFile
        Invoke-Helper @("repair")
        $rc = $LASTEXITCODE
        Remove-Item Env:KEYFILE -ErrorAction SilentlyContinue
        if ($rc -ne 0) { Die "could not read this slot's enrolment from the router" }
    } else {
        Die "no enrollment code"
    }
    $slot = [string](Invoke-Helper @("get", "slot"))
    $project = [string](Invoke-Helper @("get", "project"))
    $version = [string](Invoke-Helper @("get", "router_version"))
    $pinned = [string](Invoke-Helper @("get", "tls_pinned"))
    if ($slot -notmatch "^[A-Za-z0-9_-]+$") { Die "the router's slot id is not usable: '$slot'" }
    if (-not $Fingerprint) { $Fingerprint = $pinned }    # confirmed by you at the enrolment
    $game = Get-GameName $project
    # v0.181.347 (D60): the lanes account's keys (slot-keys-win.py keeps them), in ProgramData
    # where only administrators and SYSTEM write (sshd reads them there for that account alone);
    # never in its profile, where the account itself could add keys or plant a link
    $lanesAk = "C:\ProgramData\ssh\foundry_lanes_keys"
    $sj = @{ router = $Router; fingerprint = $pinned; slot = $slot; project = $project;
             lanes_user = $LanesUser; lanes_keys = $lanesAk }
    if ($prevLanes) { $sj.lanes_user_prev = $prevLanes }
    [IO.File]::WriteAllText($slotJson, ($sj | ConvertTo-Json), $Utf8)
    Ok "slot $slot for $project; key in $keyFile ($(if ($keysChanged) { 'new' } else { 'kept' }))"

    # ------------------------------------------------------------------------- 2b. the specs
    # v0.181.349 (D49 W4, the twin of setup-host.sh's check): this PC against the router's
    # recommended specs, before ssh, the accounts and the lanes and Studio grants below (only
    # C:\Foundry's own lock, above, comes first). The router's values (its enrolment answer) go
    # in C:\Foundry\specs.json for `foundry-slot spec-check`; none given: nothing is written, so
    # the values kept there before apply, else the module's defaults. A slot already in service
    # (Foundry installed) only warns; a new one below a minimum stops unless -InstallAnyway
    Say "2/8 this PC against the recommended specs"
    $saved = [string](Invoke-Helper @("specs-file", (Join-Path $Root "specs.json")))
    if ($LASTEXITCODE -ne 0) { Warn "could not save the router's recommended specs in $Root\specs.json: the check uses the values kept there before, or the defaults" }
    elseif (-not $saved) { Warn "the router sent no recommended specs: the check uses the values kept in $Root\specs.json before, or the defaults" }
    $global:LASTEXITCODE = 0
    $specPy = Join-Path $Root "venv\Scripts\python.exe"
    $specInService = (Test-Path $specPy) -and (Test-Path (Join-Path $Root "app\.git"))
    # C:\Foundry's own python only after a run went to the end (it locked C:\Foundry): files
    # found there before that may have been put there by any account while it was open
    $specTrusted = $specInService -and [bool]$lastComplete -and
                   (Test-Path (Join-Path $Root "app\foundry_client\slot_specs.py"))
    $specArgs = @("-P", "-m", "foundry_client.slot_specs", "--root", $Root, "--slots", "1")
    if (-not $specInService) { $specArgs += "--new" }     # a new slot: 40 GB free to build
    $specRc = -1
    $specWhy = ""
    $specOut = @()
    # in this run's private folder: a program the check starts by its bare name is never looked
    # for in the folder this installer was started from
    Push-Location $work
    try {
        if ($specTrusted) {
            # a re-run: the installed Foundry's python (its release, before this run moves it)
            $specOut = @(& $specPy @specArgs)
            $specRc = $LASTEXITCODE
        } else {
            # the first run (or no run went to the end yet, or an installed Foundry older than
            # v0.181.349): the python just installed, with this release's module from a copy in
            # this run's private folder (removed at the end); C:\Foundry\app is made only once
            # this check let the run go on
            $specSrc = Join-Path $work "specs-src"
            & git -c advice.detachedHead=false clone -q --depth 1 --branch "v$version" -- $Repo $specSrc
            if ($LASTEXITCODE -eq 0) {
                $env:PYTHONPATH = $specSrc
                try { $specOut = @(& py -3.12 @specArgs); $specRc = $LASTEXITCODE } finally { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue }
            } else {
                $specWhy = "git could not clone v$version from $Repo (exit $LASTEXITCODE)"
            }
        }
    } finally { Pop-Location }
    $global:LASTEXITCODE = 0
    if (-not $specWhy) { $specWhy = "exit $specRc" }
    foreach ($ln in $specOut) { Write-Host "   $ln" }
    $low = (@($specOut | Where-Object { [string]$_ -match '\bLOW\b' } | ForEach-Object { ([string]$_).Trim() }) -join "; ")
    if (-not $low) { $low = "see above" }
    # what a stop here leaves: the enrolment, C:\Foundry locked, and the check's own files
    $specLeft = "Only the enrolment (the slot key and slot.json in $slotDir), the lock of $Root (administrators write, other accounts read) and the check's files ($Root\specs.json when the router sent values, $Root\specs-result.json when the check ran) changed; the slot keeps its enrolment (no new code is needed: -Repair)"
    $specAdvice = "in Git Bash run as administrator: C:/Foundry/bin/foundry-slot spec-check"
    if ($specRc -eq 4) {
        if ($specInService) {
            Warn "this PC is below the recommended minimum (the LOW lines: $low): a slot already in service, a warning only"
        } elseif ($InstallAnyway) {
            Warn "this PC is below the recommended minimum (the LOW lines: $low): going on (-InstallAnyway)"
        } else {
            Die "this PC is below the recommended minimum (the LOW lines: $low). $specLeft. To install anyway, run it again with the same options plus -Repair -InstallAnyway (give -StudioUser again: the installer does not keep it)"
        }
    } elseif ($specRc -eq 0) {
        Ok "this PC meets the recommended minimum ($Root\specs-result.json)"
    } elseif ($specInService) {
        Warn "the spec check did not run ($specWhy): a slot already in service goes on; once this run is done, $specAdvice"
    } elseif ($InstallAnyway) {
        Warn "the spec check did not run ($specWhy): going on (-InstallAnyway); once this run is done, $specAdvice"
    } else {
        Die "the spec check did not run ($specWhy), so this new slot was not checked. $specLeft. To check again, run it again with the same options plus -Repair; to install without the check, run it again with the same options plus -Repair -InstallAnyway (give -StudioUser again: the installer does not keep it)"
    }

    # ------------------------------------------------------------------------------ 3. ssh
    Say "3/8 ssh access for the coordinator"
    $cap = Get-WindowsCapability -Online -Name "OpenSSH.Server*" | Select-Object -First 1
    if ($cap.State -ne "Installed") { Add-WindowsCapability -Online -Name $cap.Name | Out-Null }
    Set-Service -Name sshd -StartupType Automatic
    Start-Service sshd
    # an administrator's keys live in administrators_authorized_keys (Windows OpenSSH rule)
    $ak = "C:\ProgramData\ssh\administrators_authorized_keys"
    $keysJson = [string](Invoke-Helper @("get", "ssh_authorized_keys"))
    if (-not $keysJson) { $keysJson = "[]" }
    $keys = @()
    foreach ($k in ($keysJson | ConvertFrom-Json)) { if ([string]$k -match "^(ssh-|ecdsa-|sk-)") { $keys += [string]$k } }
    $old = if (Test-Path $ak) { Get-Content $ak } else { @() }
    $keep = @($old | Where-Object { $_ -and $_ -notmatch "foundry-managed" })
    $new = $keep + @($keys | ForEach-Object { "$_ foundry-managed" })
    [IO.File]::WriteAllLines($ak, [string[]]$new, $Utf8)
    & icacls $ak /inheritance:r /grant "Administrators:F" "SYSTEM:F" | Out-Null
    Test-Exit "icacls $ak"
    # v0.181.347 (D60): the same keys for the lanes account, in C:\ProgramData\ssh\
    # foundry_lanes_keys (administrators and SYSTEM only, as administrators_authorized_keys),
    # which sshd_config names for that account alone (a Match block this installer keeps); the
    # account's own ~\.ssh\authorized_keys is never read, so a lane's agent adds no key
    $keepL = @($(if (Test-Path $lanesAk) { Get-Content $lanesAk } else { @() }) | Where-Object { $_ -and $_ -notmatch "foundry-managed" })
    [IO.File]::WriteAllLines($lanesAk, [string[]]($keepL + @($keys | ForEach-Object { "$_ foundry-managed" })), $Utf8)
    & icacls $lanesAk /inheritance:r /grant:r "*S-1-5-32-544:F" "*S-1-5-18:F" | Out-Null
    Test-Exit "icacls $lanesAk"
    $sshdCfg = "C:\ProgramData\ssh\sshd_config"
    $cfgOld = if (Test-Path $sshdCfg) { [IO.File]::ReadAllText($sshdCfg) } else { "" }
    $cfgNew = [regex]::Replace($cfgOld, "(?s)\r?\n?# foundry-lanes begin.*?# foundry-lanes end[^\n]*\n?", "").TrimEnd() +
        "`r`n`r`n# foundry-lanes begin (install/slot.ps1, D60: the lanes account's keys; kept by Foundry)`r`n" +
        "Match User $($LanesUser.ToLowerInvariant())`r`n" +
        "    AuthorizedKeysFile __PROGRAMDATA__/ssh/foundry_lanes_keys`r`n# foundry-lanes end`r`n"
    if ($cfgNew -ne $cfgOld) {
        if ($cfgOld) { Copy-Item -Force $sshdCfg "$sshdCfg.foundry-bak" }
        [IO.File]::WriteAllText($sshdCfg, $cfgNew, $Utf8)
        & (Join-Path $env:SystemRoot "System32\OpenSSH\sshd.exe") -t
        if ($LASTEXITCODE -ne 0) {
            if ($cfgOld) { [IO.File]::WriteAllText($sshdCfg, $cfgOld, $Utf8) } else { Remove-Item -Force $sshdCfg }
            Die "sshd -t refused $sshdCfg with the lanes account's Match block (put back as it was; see sshd -t's line above: it may name another problem)"
        }
    }
    # The coordinator's slot commands are POSIX shell (cat, df, git over ssh): make Git for
    # Windows' bash the ssh shell, so a Windows slot answers them as a Linux slot does (C:/ paths
    # work there, and git-upload-pack / git-receive-pack are on its PATH)
    $bash = Join-Path $env:ProgramFiles "Git\bin\bash.exe"
    if (-not (Test-Path $bash)) { Die "Git for Windows' bash was not found at $bash" }
    New-Item -Path "HKLM:\SOFTWARE\OpenSSH" -Force | Out-Null
    New-ItemProperty -Path "HKLM:\SOFTWARE\OpenSSH" -Name DefaultShell -Value $bash -PropertyType String -Force | Out-Null
    Restart-Service sshd
    Ok "$(@($keys).Count) workstation key(s) allowed (this account and $LanesUser); sshd running with bash as its shell"

    # ------------------------------------------------------------------------------ 4. Foundry
    Say "4/8 Foundry v$version"
    $app = Join-Path $Root "app"
    $venv = Join-Path $Root "venv"
    $py = Join-Path $venv "Scripts\python.exe"
    $running = $false
    try { $null = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "http://127.0.0.1:47811/api/status" -ErrorAction Stop; $running = $true } catch {
        # 401/403 still means a client answers on the port
        if ($_.Exception.Response) { $running = $true }
    }
    if (-not (Test-Path (Join-Path $app ".git"))) {
        & git clone -q $Repo $app
        Test-Exit "git clone $Repo"
        & git -C $app -c advice.detachedHead=false checkout -q "v$version"
        Test-Exit "git checkout v$version"
    } else {
        if ($running -and (Get-ExactTag $app) -ne "v$version") {
            # v0.181.347: the running client (the lanes account's, or an earlier release's of this
            # account) cannot write C:\Foundry\app (administrators only, v0.181.345): when the
            # slot is idle it is stopped here, Foundry moves, and it starts again below
            $fs = (Join-Path $Root "bin\foundry-slot").Replace("\", "/")
            if (-not (Test-Path $fs)) {
                Die "a Foundry Client runs here and this slot has no foundry-slot to check it is idle (installed before v0.181.346): when no gate or lane session runs, stop it (tray -> Quit, or Stop-ScheduledTask 'Foundry lanes client'), then run this again"
            }
            & $bash -lc "'$fs' idle" | Out-Null
            if ($LASTEXITCODE -ne 0) { Die "the slot is busy (a gate, a lane's session or Studio's MCP runs; or foundry-slot idle failed): run this again when it is idle" }
            $null = Stop-SignInClient $venv $lanesAcct.Sid
            Stop-ScheduledTask -TaskName "Foundry lanes client" -ErrorAction SilentlyContinue
            $null = Stop-SignInClient $venv
            if ($oldLanesSid) { $null = Stop-SignInClient $venv $oldLanesSid }
            # the Studio account's client runs from the same venv and app: it starts again below
            if ($studio) { $studioStopped = Stop-SignInClientOf $venv $studio.Sid }
            $running = $false
            Ok "the running client stopped for the move to v$version (it starts again below)"
        }
        & git -C $app fetch -q --tags $Repo
        Test-Exit "git fetch"
        & git -C $app -c advice.detachedHead=false checkout -q "v$version"
        Test-Exit "git checkout v$version"
    }
    Read-Pins (Join-Path $app "install\pins.env") $Pins
    if (-not (Test-Path $py)) { & py -3.12 -m venv $venv; Test-Exit "python -m venv" }
    & $py -m pip install -q --upgrade pip
    Test-Exit "pip install --upgrade pip" -Soft
    & $py -m pip install -q -e "$app[client]"
    Test-Exit "pip install Foundry"
    if (-not $SkipTools) {
        foreach ($p in @(@("@kilocode/cli", $Pins.KILO_VERSION, $Pins.KILO_INTEGRITY),
                         @("@opencode/cli", $Pins.OPENCODE_VERSION, $Pins.OPENCODE_INTEGRITY))) {
            $got = (& npm view "$($p[0])@$($p[1])" dist.integrity) | Select-Object -First 1
            Test-Exit "npm view $($p[0])@$($p[1])"
            if ([string]$got -ne $p[2]) { Die "npm's $($p[0])@$($p[1]) does not have the pinned integrity (install\pins.env)" }
            # v0.181.347 (D60): in C:\Foundry\npm, which every account reads (npm -g alone puts
            # them in this account's profile, where the lanes account's client finds nothing)
            & npm install -g --prefix (Join-Path $Root "npm") "$($p[0])@$($p[1])" | Out-Null
            Test-Exit "npm install $($p[0])@$($p[1])"
        }
    }
    Ok "Foundry in $app; Kilo $($Pins.KILO_VERSION), OpenCode $($Pins.OPENCODE_VERSION) in $(Join-Path $Root 'npm')"

    # ------------------------------------------------------------------------------ 5. stores
    Say "5/8 the game copy and the lane store"
    # the layout foundry_coordinator/slots.py derives for an os = windows slot
    # (WINDOWS_HOST_ROOT = C:/Foundry/studio-slot): the game copy and the Foundry mirror + checkout
    $mirror = Join-Path $slotDir "$game.git"
    if (-not (Test-Path $mirror)) { & git init -q --bare $mirror; Test-Exit "git init $mirror" }
    $fmirror = Join-Path $slotDir "foundry.git"
    if (-not (Test-Path $fmirror)) { & git init -q --bare $fmirror; Test-Exit "git init $fmirror" }
    $fdir = Join-Path $slotDir "foundry"
    if (-not (Test-Path (Join-Path $fdir ".git"))) { & git clone -q $fmirror $fdir; Test-Exit "git clone $fmirror" -Soft }
    $lanes = Join-Path $Root "lanes"
    New-Item -ItemType Directory -Force -Path $lanes | Out-Null
    # v0.181.345: C:\Foundry is written only by administrators (elevated: the coordinator's ssh
    # commands for upkeep, this installer) and SYSTEM (it inherited C:\'s Authenticated Users:
    # Modify). Everyone else reads. So neither the Studio account (D59) nor the lanes account
    # (D60) changes what SYSTEM and the elevated admin run here (the venv, app, bin, npm, the
    # slot's Foundry checkout, slot.env). Folders locked on their own (secrets, the relay folder,
    # the slot key) keep their permissions. v0.181.347 (D60): the lanes account, which runs the
    # lanes, Rojo and the gate's checkout and pipeline, writes only C:\Foundry\lanes, the game
    # copies (studio-slot\work), the checkout's marks (studio-slot\state) and the secrets.
    # Before any client starts: what an earlier client made here (its __pycache__) is owned by
    # administrators again, so no one else may change its permissions
    # v0.181.347 (D60): no link under the folders the lanes account changes, and /L, so the walk
    # never leaves C:\Foundry
    foreach ($d in (Join-Path $Root "lanes"), (Join-Path $Root "secrets"),
                   (Join-Path $slotDir "work"), (Join-Path $slotDir "state")) { Assert-NoReparse $d }
    & icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null
    Test-Exit "icacls $Root /setowner"
    & icacls $Root /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" `
        "*S-1-5-32-545:(OI)(CI)RX" | Out-Null
    Test-Exit "icacls $Root"
    $workDir = Join-Path $slotDir "work"
    $stateDir = Join-Path $slotDir "state"
    New-Item -ItemType Directory -Force -Path $workDir, $stateDir | Out-Null
    # the checkout's marks moved into state\ (v0.181.347): an earlier release's go along
    foreach ($m in ".foundry-sync", ".reseeded") {
        $oldMark = Join-Path $slotDir $m
        if ((Test-Path $oldMark) -and -not (Test-Path (Join-Path $stateDir $m))) { Move-Item -Force $oldMark $stateDir }
        elseif (Test-Path $oldMark) { Remove-Item -Force $oldMark }
    }
    foreach ($d in $lanes, $workDir, $stateDir) {
        # an earlier release gave this account's client the lanes; the lanes account has them now
        & icacls $d /remove:g "*$($lanesAcct.Me)" | Out-Null
        Test-Exit "icacls $d /remove"
        & icacls $d /grant:r "*$($lanesAcct.Sid):(OI)(CI)M" | Out-Null
        Test-Exit "icacls $d"
    }
    # the slot key: the lanes account reads it (slot-secrets before each checkout)
    if (Test-Path $keyFile) {
        & icacls $keyFile /grant "*$($lanesAcct.Sid):(R)" | Out-Null
        Test-Exit "icacls $keyFile"
    }
    if ($studio) {
        # v0.181.348 (D61): the Studio account (signed in to by the slot's owner, who may be
        # another user than the projects whose lanes run here) never reads the lane store, the
        # game copies or the game mirrors: a deny read entry each, inherited below (no link
        # under lanes and work: checked above; the mirrors are written by administrators only)
        $deny = @($lanes, $workDir) + @(Get-ChildItem -LiteralPath $slotDir -Directory -Filter "*.git" -Force |
                                         Where-Object { $_.Name -ine "foundry.git" } | ForEach-Object { $_.FullName })
        foreach ($d in $deny) {
            & icacls $d /deny "*$($studio.Sid):(OI)(CI)RX" /L /C /Q | Out-Null
            Test-Exit "icacls $d /deny"
        }
        Ok "the lane store, the game copies and mirrors are closed to $($studio.Name)"
    }
    # git refuses folders another account owns: the lanes account trusts C:\Foundry's (the game
    # mirrors, copies and lane stores, all owned by administrators)
    $gv = [string](& git --version)
    if ($gv -notmatch "(\d+)\.(\d+)\.(\d+)" -or [version]"$($Matches[1]).$($Matches[2]).$($Matches[3])" -lt [version]"2.46.0") {
        Die "$gv is too old: the lanes account trusts C:/Foundry/* (safe.directory with /*, Git 2.46 or newer): winget upgrade --id Git.Git, then run this again"
    }
    # written by that account itself (its ~\.gitconfig is never read or written here): one line,
    # however often this runs (--replace-all with a value pattern adds it when missing)
    $gitExe = (Get-Command git -ErrorAction Stop).Source
    $rc = Invoke-AsAccount $lanesAcct @("config", "--global", "--replace-all", "safe.directory", "C:/Foundry/*", "^C:/Foundry/\*$") $gitExe
    if ($rc -ne 0) { Warn "$LanesUser's git did not trust C:/Foundry/* (exit ${rc}: a broken .gitconfig of $LanesUser, or Task Scheduler cannot run as it): its checkouts fail until it is fixed" }
    $store = Join-Path $lanes "$project.git"
    if (-not (Test-Path $store)) {
        & git clone -q --bare --shared $mirror $store
        if ($LASTEXITCODE -ne 0) { & git init -q --bare $store; Test-Exit "git init $store" }
    }
    Ok "copy $mirror; lane store $store"
    # v0.181.343 (Windows slot parity D49 W1): the project this slot serves, for the
    # coordinator's ssh commands (an ssh shell has no container environment: slots.py guard_sh
    # reads slot.env), and slot-proc (the busy check and stop by command line) in C:\Foundry\bin
    if ($project -notmatch '^[A-Za-z0-9_.-]{1,64}$' -or $game -notmatch '^[A-Za-z0-9_.-]{1,64}$') {
        Die "the router named an unexpected project or game ($project / $game)"
    }
    # v0.181.346 (D49 W3): the router and its pinned certificate too (neither is a secret), for
    # slot-secrets before each gate and after a reseed (foundry-slot reseed changes the project)
    # v0.181.347 (D60): the lanes account (foundry-slot's push-check runs only as it)
    [IO.File]::WriteAllText((Join-Path $slotDir "slot.env"),
        ("FOUNDRY_SLOT=$slot`nSLOT_PROJECT=$project`nFOUNDRY_PROJECT=$project`nSLOT_GAME=$game`n" +
         "FOUNDRY_URL=$Router`nFOUNDRY_TLS_FINGERPRINT=$pinned`n" +
         "LANES_USER=$LanesUser`n" +
         # v0.181.348 (D61): the Studio account `foundry-slot reseed --signout` resets
         "STUDIO_USER=$(if ($studio) { $studio.Name } else { '' })`n"), $Utf8)
    $bin = Join-Path $Root "bin"
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    Copy-Item -Force (Join-Path $app "contrib\studio-slot\windows\slot-proc") (Join-Path $bin "slot-proc")
    # v0.181.344 (D58): the Studio MCP wrappers the coordinator's sessions start over ssh; they
    # reach Studio through the Foundry Client's relay (studio.mcp_relay)
    # v0.181.345 (D49 W2): slot-checkout and studio-reopen, the gate's (Studio through the
    # Studio account's client)
    # v0.181.346 (D49 W3): foundry-slot (status, idle, reseed, doctor: the coordinator's slot
    # pool and upkeep) and slot-secrets (the slot's settings before each gate)
    # v0.181.348 (D61): studio-reset.ps1 (foundry-slot reseed --signout runs it, elevated)
    foreach ($w in "studio-mcp-official", "robloxstudio-mcp", "slot-checkout", "studio-reopen",
                   "foundry-slot", "slot-secrets", "studio-reset.ps1") {
        Copy-Item -Force (Join-Path $app "contrib\studio-slot\windows\$w") (Join-Path $bin $w)
    }
    # v0.181.349 (D49 W4): the scripts' release, one line (foundry-slot status prints it as
    # "scripts: v<release>"; Fleet shows it, and when it is older than the coordinator)
    [IO.File]::WriteAllText((Join-Path $bin ".release"), "$version`n", $Utf8)
    Ok "slot.env ($project) and $bin\slot-proc, studio-mcp-official, robloxstudio-mcp, slot-checkout, studio-reopen, foundry-slot, slot-secrets, studio-reset.ps1 (release $version in .release)"

    # ------------------------------------------------------------------------------ 6. secrets
    Say "6/8 secrets"
    $sec = Join-Path $Root "secrets"
    # v0.181.347 (D60): the lanes account's client and slot-secrets read and write them
    Lock-LanesFolder $sec $lanesAcct.Sid
    $env:FOUNDRY_URL = $Router; $env:FOUNDRY_PROJECT = $project; $env:FOUNDRY_SLOT = $slot
    $env:SLOT_PROJECT = $project            # v0.181.306: the project this slot serves
    $env:FOUNDRY_TLS_FINGERPRINT = $pinned
    $env:FOUNDRY_SLOT_KEY_FILE = $keyFile; $env:FOUNDRY_SECRETS_DIR = $sec
    $env:FOUNDRY_SECRETS_ALLOW_DISK = "1"     # no tmpfs on Windows: a folder only this user can read
    & $py (Join-Path $app "contrib\studio-slot\slot-secrets.py")
    Test-Exit "slot-secrets (Lanes: on for $slot on Access -> Machines?)" -Soft
    foreach ($f in @("foundry_key_kilo.txt", "foundry_key_opencode.txt")) {
        if (-not (Test-Path (Join-Path $sec $f))) { Warn "no $f yet: press Lanes: on for $slot, then run this again" }
    }

    # ------------------------------------------------------------------------------ 7. client
    Say "7/8 the Foundry Client (lanes on, 127.0.0.1 only)"
    $laneDir = Join-Path $sec "lane"
    New-Item -ItemType Directory -Force -Path $laneDir | Out-Null      # as $sec (inherited)
    $store_file = Join-Path $laneDir "client-secrets.json"
    $vals = @{}
    if (Test-Path $store_file) {
        # a re-run keeps the Kilo / OpenCode server passwords (and anything else stored there)
        try { ((Get-Content -Raw -Encoding UTF8 $store_file | ConvertFrom-Json)."foundry-client").PSObject.Properties |
                ForEach-Object { $vals[$_.Name] = [string]$_.Value } } catch { $vals = @{} }
    }
    foreach ($pw in @("KILO_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD")) {
        if (-not $vals[$pw]) { $vals[$pw] = New-Password }
    }
    foreach ($p in @(@("FOUNDRY_KEY_KILO", "foundry_key_kilo.txt"), @("FOUNDRY_KEY_OPENCODE", "foundry_key_opencode.txt"))) {
        $f = Join-Path $sec $p[1]
        if (Test-Path $f) { $vals[$p[0]] = (Get-Content -Raw -Encoding UTF8 $f).Trim() }
    }
    Write-Private $store_file (@{ "foundry-client" = $vals } | ConvertTo-Json) $lanesAcct.Sid "M"
    $vals = $null
    # client.toml: every value on a new file; a re-run fills only what is unset, so your edits stay
    $want = @{
        client = @{ backend_url = $Router; secret_store = "file"; secrets_file = $store_file;
                    relay_enabled = $false; update_check = $false }
        workspace = @{ game = $lanes }
        lane = @{ enabled = $true; root = $lanes; secrets_file = (Join-Path $laneDir "lane.json"); listen = "127.0.0.1" }
        components = @{
            kilo = @{ enabled = $true; port = 4096; secrets = @("KILO_SERVER_PASSWORD", "FOUNDRY_KEY_KILO");
                      path = "C:/Foundry/npm/kilo.cmd" }
            opencode = @{ enabled = $true; port = 4097; secrets = @("OPENCODE_SERVER_PASSWORD", "FOUNDRY_KEY_OPENCODE");
                          path = "C:/Foundry/npm/opencode.cmd" }
            coordinator = @{ enabled = $false }
            supervisor = @{ enabled = $false }
        }
    }
    $gameCopy = "C:/Foundry/studio-slot/work/$game"
    if ($studio) {
        # v0.181.345 (D49 W2): this account's client serves the game copy with Rojo (the
        # slot's Studio connects to it on 127.0.0.1); slot-checkout restarts or stops it
        $want.components.rojo = @{ enabled = $true; project = $gameCopy; port = 34872 }
    }
    # v0.181.347 (D60): the lanes account's client (its settings in its own profile, written by
    # that account), started at boot without a sign-in and without administrator rights; this
    # account runs none
    $cfgChanged = Write-AccountSettings $lanesAcct $want
    Push-Location $app
    # this account's own sign-in entry (an earlier release ran the lanes from it)
    & $py -m foundry_client remove-autostart | Out-Null
    Test-Exit "remove-autostart" -Soft
    $act = New-ScheduledTaskAction -Execute (Join-Path $venv "Scripts\pythonw.exe") `
        -Argument "-m foundry_client run --headless" -WorkingDirectory $app
    $prin = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$LanesUser" -LogonType S4U -RunLevel Limited
    $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName "Foundry lanes client" -Action $act -Trigger (New-ScheduledTaskTrigger -AtStartup) `
        -Principal $prin -Settings $set -Force | Out-Null
    Pop-Location
    # an earlier release's client of this account stops, with its servers (its sign-in entry or
    # its boot task); the lanes account's starts again when it was running and its settings or
    # key changed (a code re-enrols: the old key is revoked), or is started when none runs
    $stoppedMine = Stop-SignInClient $venv
    # a lanes account changed: its predecessor's client stops (it holds the client's ports)
    if ($oldLanesSid -and (Stop-SignInClient $venv $oldLanesSid)) { $stoppedMine = $true }
    $restart = $stoppedMine -or ($running -and ($keysChanged -or $cfgChanged))
    if ($restart -and -not $stoppedMine -and (Test-SlotIdle) -eq $false) {
        # never under a gate or a lane's session: it takes the new settings or key at its next start
        Warn "the lanes account's client keeps its old settings or key: the slot is busy; when it is idle, run this again (or Stop-ScheduledTask, then Start-ScheduledTask 'Foundry lanes client')"
        $restart = $false
    }
    if ($restart) {
        # its client and the servers it started first (taskkill /T), then its task
        $null = Stop-SignInClient $venv $lanesAcct.Sid
        Stop-ScheduledTask -TaskName "Foundry lanes client" -ErrorAction SilentlyContinue
    }
    if (-not $NoStart -and ($restart -or -not $running)) {
        Start-ScheduledTask -TaskName "Foundry lanes client"
        Ok "the lanes account's client started (task 'Foundry lanes client')"
    }
    Ok "$LanesUser's client settings written; it starts at boot (task 'Foundry lanes client')$(if ($studio) { "; Rojo serves $gameCopy" })"

    $studioReady = $false
    if ($studio) {
        # ------------------------------------------------------------ 7b. the Studio account
        # v0.181.345 (D49 W2, D58/D59): Studio runs in $($studio.Name)'s desktop session; its
        # Foundry Client there runs Studio's MCP servers and its reopen for the gate (the relay)
        Say "7/8 the Studio account $($studio.Name) (D59)"
        $relayDir = Join-Path $slotDir "relay"
        New-Item -ItemType Directory -Force -Path $relayDir | Out-Null
        # v0.181.347 (D60): the lanes account reads the relay file (the gate's checkout and the
        # lanes' Studio MCP run as it); administrators too (the upkeep's doctor)
        & icacls $relayDir /inheritance:r /grant:r "*$($studio.Sid):(OI)(CI)M" "*$($lanesAcct.Sid):(OI)(CI)RX" `
            "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" | Out-Null
        Test-Exit "icacls $relayDir"
        $place = Read-SlotPlace
        $sw = @{
            client = @{ backend_url = $Router; relay_enabled = $false; update_check = $false;
                        api_port = 47812; secret_store = "file" }
            lane = @{ enabled = $false }
            components = @{ kilo = @{ enabled = $false }; opencode = @{ enabled = $false };
                            coordinator = @{ enabled = $false }; supervisor = @{ enabled = $false };
                            rojo = @{ enabled = $false } }
            studio = @{ mcp_relay = $true; mcp_relay_file = "C:/Foundry/studio-slot/relay/mcp-relay.json";
                        mcp_relay_reader = $lanesAcct.Sid; idle_minutes = 0; max_per_hour = 20;
                        rojo_auto_sync = $true; title_match = "[SLOT-" }
        }
        if ($place.place -gt 0 -and $place.universe -gt 0) {
            $sw.studio.auto_reopen = $true
            $sw.studio.place_id = $place.place
            $sw.studio.universe_id = $place.universe
            $sw.studio.never_place_ids = @($place.never)
        } else {
            Warn "the slot's router settings name no place yet: the Studio reopen and Studio gates stay off (set the slot's place on Access -> Machines, then run this again)"
        }
        # v0.181.347 (D60): written by that account (never by this elevated installer in its
        # profile); the relay's settings are this installer's, whatever an earlier release
        # wrote (its reader was the admin account): --force sets them
        $studioChanged = Write-AccountSettings $studio $sw @("studio.mcp_relay", "studio.mcp_relay_file", "studio.mcp_relay_reader")
        $relayFile = Join-Path $relayDir "mcp-relay.json"
        if ($studioChanged -and -not $studioStopped -and (Test-SlotIdle) -eq $false) {
            Warn "$($studio.Name)'s client keeps its old settings: the slot is busy; they apply at its next start (run this again when the slot is idle, or sign $($studio.Name) out and in)"
        } elseif ($studioChanged -or $studioStopped) {
            # its running client reads them at its start: it starts again when the account is
            # signed in (else at its next sign-in), and writes its relay file again
            $tStop = Get-Date
            if ($studioStopped -or (Stop-SignInClientOf $venv $studio.Sid)) {
                Start-ScheduledTask -TaskName "Foundry Studio client" -ErrorAction SilentlyContinue
                for ($i = 0; $i -lt 60; $i++) {
                    if ((Test-Path $relayFile) -and (Get-Item $relayFile).LastWriteTime -gt $tStop) { break }
                    Start-Sleep -Milliseconds 500
                }
            }
        }
        $act = New-ScheduledTaskAction -Execute (Join-Path $venv "Scripts\pythonw.exe") `
            -Argument "-m foundry_client run --headless" -WorkingDirectory $app
        $prin = New-ScheduledTaskPrincipal -UserId $studio.Full -LogonType Interactive -RunLevel Limited
        $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        Register-ScheduledTask -TaskName "Foundry Studio client" -Action $act `
            -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $studio.Full) -Principal $prin -Settings $set -Force | Out-Null
        Ok "relay folder $relayDir; $($studio.Name)'s client settings written; it starts when $($studio.Name) signs in (task 'Foundry Studio client')"
        # Studio gates run here once that client has written its relay file (it signed in)
        if ($sw.studio.auto_reopen -and (Test-Path $relayFile) -and -not (Test-Reader $relayFile $lanesAcct.Sid)) {
            Warn "$relayFile does not let $LanesUser read it yet (its client started before this run): sign $($studio.Name) out and in again, then run this again; until then the slot gets no Studio work"
        } elseif ($sw.studio.auto_reopen -and (Test-Path $relayFile)) {
            $studioReady = $true
        } elseif ($sw.studio.auto_reopen) {
            Warn "$($studio.Name)'s Foundry Client has not written its relay file yet: sign in to $($studio.Name) (its client starts), then run this again; until then the slot gets no Studio work"
        }
    } else {
        # a run before with -StudioUser: its task goes (the lanes account's client stays; its
        # Rojo stays set up: turn it off on its page if you like)
        if (Get-ScheduledTask -TaskName "Foundry Studio client" -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName "Foundry Studio client" -Confirm:$false -ErrorAction SilentlyContinue
            Ok "the Studio account's task removed"
        }
        Warn "no -StudioUser: this slot holds lanes but runs no Studio gate (D59: run this again with -StudioUser <the non-admin account that runs Studio>)"
    }

    # the workstation keys stay in step: a task every 5 minutes as SYSTEM (slot-keys-win.py)
    $taskPy = Join-Path $app "install\slot-keys-win.py"
    & $py $taskPy --root $Root
    Test-Exit "the first key sync" -Soft
    $action = New-ScheduledTaskAction -Execute $py -Argument "`"$taskPy`" --root `"$Root`"" -WorkingDirectory $app
    $trigger = @((New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)),
                 (New-ScheduledTaskTrigger -AtStartup))
    $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName "Foundry slot keys" -Action $action -Trigger $trigger `
        -Principal $principal -Force | Out-Null
    Ok "key refresh every 5 minutes (scheduled task 'Foundry slot keys')"

    # v0.181.347 (D60): a lanes account named before and changed now keeps nothing given here
    if ($oldLanesSid) {
        foreach ($x in $lanes, $workDir, $stateDir, $sec, $keyFile, (Join-Path $slotDir "relay")) {
            if (Test-Path $x) { & icacls $x /remove:g "*$oldLanesSid" /T /L /C /Q | Out-Null; $global:LASTEXITCODE = 0 }
        }
    }
    if ($prevLanes) {
        $sj.Remove("lanes_user_prev")
        [IO.File]::WriteAllText($slotJson, ($sj | ConvertTo-Json), $Utf8)
        Ok "the previous lanes account ($prevLanes) has no access here any more"
        Warn "the previous lanes account ($prevLanes) may still log in over ssh with keys in its own ~\.ssh: disable it (net user $prevLanes /active:no) or remove it"
    }

    # ------------------------------------------------------------------------------ 8. ready
    Say "8/8 ready"
    $env:KEYFILE = $keyFile
    # v0.181.345 (D49 W2): Studio gates run here only with the Studio account set up (7b)
    $env:STUDIO_GATE = if ($studioReady) { "1" } else { "0" }
    $env:LANES_USER = $LanesUser            # v0.181.347 (D60)
    Invoke-Helper @("ready") | ForEach-Object { if ($_) { Write-Host $_ } }
    $rc = $LASTEXITCODE
    Remove-Item Env:KEYFILE, Env:STUDIO_GATE, Env:LANES_USER -ErrorAction SilentlyContinue
    if ($rc -eq 0) { Ok "the router switched $slot on" } else { Warn "could not report ready (exit $rc)" }
    Push-Location $app
    & $py -m foundry_client doctor --platform
    Test-Exit "doctor --platform" -Soft
    Pop-Location
    # v0.181.349: this run went to the end (step 5 locked C:\Foundry again): a later run may
    # start C:\Foundry's own python before it moves Foundry (the spec check, 2b). Written only
    # here, in HKLM (administrators only), never in C:\Foundry. A failed write only warns: the
    # run itself is done (the next run checks C:\Foundry's owners again and writes it then).
    # RootCreated (C:\Foundry's creation time, UTC ticks) binds the mark to this folder: one
    # removed and made again has another, and its next run checks the owners again
    try {
        if (-not (Test-Path -LiteralPath $doneKey)) { $null = New-Item -Path $doneKey -Force }
        $rootTicks = [string](Get-Item -LiteralPath $Root -Force -ErrorAction Stop).CreationTimeUtc.Ticks
        $null = New-ItemProperty -LiteralPath $doneKey -Name RootCreated -Value $rootTicks -PropertyType String -Force
        $null = New-ItemProperty -LiteralPath $doneKey -Name CompleteRun -Value $version -PropertyType String -Force
    } catch {
        Warn "could not record this complete run in $doneKey ($($_.Exception.Message)): the next run checks $Root's owners again"
    }
} finally {
    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}
Write-Host "`nLeft for you: install Roblox Studio and sign in once (in the Studio account); install Rokit in the lanes account $LanesUser (signed in as it: the gate's checkout runs its rokit and wally); on Access -> Machines, Lanes: on for $slot (the router set os = windows and studio = native when the slot was added as Windows)." -ForegroundColor White
