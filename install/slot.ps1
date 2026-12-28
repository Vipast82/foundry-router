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
       (OS: Windows) for this slot's key (a file only administrators and SYSTEM can read,
       never readable by another account even for a moment; never printed). Run again WITHOUT
       a code it repairs / upgrades with the key it has. Every value the router sends that goes
       into a URL, a path or slot.env (its release, the project, the game) is checked first.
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
       (install\slot-keys-win.py, the twin of the Linux foundry-slot-keys timer). v0.181.351:
       only this account and the lanes account log in (AllowUsers), never with a password
       (a managed block at the top of sshd_config, checked with sshd -t and, for each of the
       two accounts, sshd -T -C). This account must be the one the router names as the slot's
       admin (its ssh user on Access -> Machines), and -LanesUser the lanes account the router
       keeps: both are checked right after the enrolment, before anything else changes
    4. Foundry at the router's version in C:\Foundry\app (a venv in C:\Foundry\venv; pip at
       exact versions, v0.181.351). v0.181.354 (D62): from here to the client restarts (7) the
       run holds the slot lock foundry-slot reseed and the gate take, so neither starts meanwhile.
       A lane session or a Studio MCP session that runs then is stopped by the restarts (the
       idle check waits only for gates and reseeds): run it when the slot is idle
    5. the game copy the coordinator pushes to, and the lane store that borrows its objects
    6. secrets: slot-secrets pulls this slot's values, with the slot key, into
       C:\Foundry\studio-slot\admin-secrets (administrators and SYSTEM only, v0.181.351);
       C:\Foundry\secrets is the lanes account's (its own pulls, with its lanes key)
    7. the lanes account's Foundry Client with [lane] on (127.0.0.1 only), started at boot; the
       Kilo and OpenCode server passwords and your client.toml edits are kept on a re-run
    8. tells the router the slot is ready, asks it for the lanes account's own key (it only
       pulls; C:\Foundry\studio-slot\lanes-key.txt, v0.181.351), then
       `foundry-client doctor --platform`

  -StudioUser <account> (v0.181.345, D49 W2, D58/D59): the second, non-admin Windows account
  that runs Studio and holds the owner's Roblox sign-in (make it yourself, sign in to it once,
  install Roblox Studio there and sign in to Roblox). This installer then:
    - gives it the relay folder C:\Foundry\studio-slot\relay (that account may write below
      it, never the folder itself; the lanes account may read, administrators and SYSTEM;
      nothing inherited);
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
      and locks the lane store and the game copies again). v0.181.354 (D62): those folders and
      the game mirrors inherit nothing (only administrators, SYSTEM and the lanes account), so no
      other account reads them whatever its name; the deny entries stay. The slot's
      owner signs in to it by Remote Desktop: it must be in Remote Desktop Users (a warning
      says so when it is not).
    - v0.181.354 (D62): kept in slot.json (studio_user and its SID); a later run naming another
      account, or none, takes the old one's grants on the relay folder, its client and its task
      away (as for a changed lanes account).
  Without it the slot holds lanes but runs no Studio gate (a run before with it is undone: its
  task goes). Every run makes C:\Foundry writable only by administrators (elevated) and
  SYSTEM, owned by administrators; other accounts read, and the lanes account writes only its
  folders (below).

  -LanesUser <account> (v0.181.347, D60; required): the third, non-admin Windows account that
  runs the lanes, Rojo and the gate's pipeline (the game copy's tools), so none of them runs as
  this (admin, upkeep) account. Make it yourself (a standard account, not the Studio account)
  and sign in to it once. It and -StudioUser must be standard accounts: account-check.ps1
  (v0.181.351) reads every privileged local group by SID, and the account's and its groups'
  rights through the LSA, and only "standard" passes. This
  installer then:
    - allows the workstation keys for that account in C:\ProgramData\ssh\foundry_lanes_keys
      (administrators and SYSTEM only), which sshd_config names for it alone (a Match block;
      the task "Foundry slot keys" keeps it in step), so the coordinator logs in as it for the
      lanes and the gate's checkout and pipeline; its own ~\.ssh is never read;
    - lets it write only below C:\Foundry\lanes, C:\Foundry\studio-slot\work (the game copies)
      and C:\Foundry\studio-slot\state (the checkout's marks), never those folders themselves,
      add, replace and remove files (no folder) in C:\Foundry\secrets, and read its own lanes
      key (v0.181.351: never the slot key); trusts C:\Foundry's git folders in its
      ~\.gitconfig (safe.directory C:/Foundry/*: Git 2.46 or newer); refuses a link under
      those folders. v0.181.354 (D62): lanes, work, state, the Rokit home and the game mirrors
      inherit nothing from C:\Foundry: administrators and SYSTEM, that account (the mirrors:
      read only) and nobody else; in state it adds files only (its marks, no folder);
    - v0.181.353 (D62): installs Rokit (pinned, its SHA-256 checked) in C:\Foundry\tools, with
      the lanes account's Rokit home in C:\Foundry\studio-slot\rokit (outside its profile);
      records what it writes for both accounts in C:\Foundry\studio-slot\account-setup (only
      administrators), so a change of user writes it again in their fresh profiles
      (account-setup.ps1, which also writes the safe.directory line and the Rokit variables
      again as the lanes account);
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

  -Unattended (v0.181.355, slot upgrade; only with -Repair): nothing is asked. Every question
  (the router's address, a code, the router's certificate, any Read-Host) stops the run instead,
  saying it needs an answer and to run install\slot.ps1 -Repair by hand. The router's own copy of
  this script gets it too. C:\Foundry\bin\slot-upgrade.ps1 runs it so (`foundry-slot upgrade`,
  the coordinator's upkeep with slot_auto_upgrade on: a one-shot task as this account). A run
  that goes to the end exits 0.

  The router's copy (v0.181.356): when this script is not the router's release, that release's
  install/slot.ps1 and install/pins.env are downloaded and checked against its SHA256SUMS before
  the copy runs (a mismatch stops, nothing changed). From v0.181.356 on a release with no line
  for it, or no SHA256SUMS read, stops too, unless FOUNDRY_SETUP_SHA256=<hex> pins the copy or
  FOUNDRY_ALLOW_UNVERIFIED=1 runs it unverified (neither under -Unattended). An unattended run
  whose SHA256SUMS cannot be read yet exits 12 (the slot's upgrade tries again later).

  Foundry itself (v0.181.363) comes from the router's release sources: GitHub, or a copy on
  the LAN git server too when the router names one and is reached over https. Every source
  that answers must name the same commit; else the run stops before anything is stopped or
  moved. -Repo <url> takes Foundry from there and does not read the list.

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
    [string]$Fingerprint = "",         # an https router's certificate SHA-256 (self-signed); empty = it must
                                       # be one this PC trusts; none = forget the stored one
    [string]$Root = "C:\Foundry",
    [string]$Repo = "https://github.com/Vipast82/foundry-router.git",
    [switch]$Repair,                   # no code: repair / upgrade with this slot's enrolment
    [switch]$Reenrol,                  # ask for a code even on an enrolled slot
    [switch]$SkipTools,
    [switch]$NoStart,
    [switch]$Matched,                  # set when the router's own copy of this script runs
    [string]$StudioUser = "",          # v0.181.345 (D59): the non-admin account that runs Studio
    [string]$LanesUser = "",           # v0.181.347 (D60): the non-admin account that runs the lanes
    [switch]$InstallAnyway,            # v0.181.349 (D49 W4): go on below the recommended specs
    [switch]$Unattended                # v0.181.355 (slot upgrade): every question stops the run (only with -Repair)
)
$ErrorActionPreference = "Stop"
$Utf8 = New-Object System.Text.UTF8Encoding($false)      # no BOM: tomllib and git read these
$repoGiven = $PSBoundParameters.ContainsKey("Repo")      # v0.181.363 (R5b): the router's list is not read

function Say([string]$t) { Write-Host "`n== $t" -ForegroundColor White }
function Ok([string]$t) { Write-Host "   OK  $t" -ForegroundColor Green }
function Warn([string]$t) { Write-Host "   !   $t" -ForegroundColor Yellow }
function Die([string]$t) { Write-Host "`nX $t" -ForegroundColor Red; exit 1 }
# the address with its scheme, "" = the person must say which (as the shell installers' with_scheme):
# ports 443 and 11436, and a DNS name alone, are https, so a code never goes to a public name in clear;
# an IP address, a single name, a home-only name (router.lan) with a port and the router's plain port
# 11435 stay http; a home-only name alone, or a public name with another port, is asked about
function Add-Scheme([string]$Address) {
    if ($Address -match '^https?://') { return $Address }
    $h = ($Address -split '/')[0].ToLowerInvariant()
    if ($h -match ':(443|11436)$') { return "https://$Address" }
    $n = ($h -split ':')[0]
    if ($h -notmatch '^\[|:11435$' -and $n -match '\.' -and $n -match '[^0-9.]') {
        $local = $n.TrimEnd('.') -match '\.(lan|local|home|internal|localdomain|localhost|home\.arpa)$'
        if ($local -eq ($h -eq $n)) { return "" }
        if (-not $local) { return "https://$Address" }
    }
    return "http://$Address"
}
# v0.181.351: a value from the router shown in a message: printable ASCII only, cut to 80
function Format-Shown([string]$t) { $s = $t -replace '[^\x20-\x7e]', '?'; if ($s.Length -gt 80) { $s = $s.Substring(0, 80) + "..." }; return $s }
# every native command is checked: a failed git / pip / npm / icacls never passes unnoticed
function Test-Exit([string]$What, [switch]$Soft) {
    if ($LASTEXITCODE -ne 0) {
        if ($Soft) { Warn "$What (exit $LASTEXITCODE)" } else { Die "$What failed (exit $LASTEXITCODE)" }
    }
}
function Get-LinkCount([string]$Path) {
    # v0.181.351 (review): how many names (hard links) a file has, as studio-reset.ps1 reads it: on
    # a handle that asks only to read its attributes and never follows a link
    # (FILE_FLAG_OPEN_REPARSE_POINT); -1 when it cannot be read. An elevated icacls (an owner, a
    # reset, an inherited entry) on one of a file's names changes the file itself, so on its
    # other names too: another account could have linked a file of the system into its folder
    try {
        if (-not ('FoundrySlotLinks' -as [type])) {
            Add-Type -TypeDefinition @'
#pragma warning disable 169, 414, 649
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class FoundrySlotLinks {
    [StructLayout(LayoutKind.Sequential)]
    private struct Info {
        public uint Attributes;
        public uint CreatedLow, CreatedHigh, AccessedLow, AccessedHigh, WrittenLow, WrittenHigh;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFileW(string name, uint access, uint share,
        IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle h, out Info info);
    public static long Count(string path) {
        path = path.Replace('/', '\\');
        if (!path.StartsWith(@"\\?\")) { path = @"\\?\" + path; }
        // FILE_READ_ATTRIBUTES, share all, OPEN_EXISTING, the link itself (never its target),
        // a folder too
        using (SafeFileHandle h = CreateFileW(path, 0x80, 7, IntPtr.Zero, 3,
                                              0x00200000 | 0x02000000, IntPtr.Zero)) {
            if (h.IsInvalid) { return -1; }
            Info i;
            if (!GetFileInformationByHandle(h, out i)) { return -1; }
            return i.Links;
        }
    }
}
'@
        }
        return [FoundrySlotLinks]::Count($Path)
    } catch { return -1 }
}
function Assert-OneName([string]$Path, [string]$Who = "another account") {
    # v0.181.351 (review): a file this installer changes the permissions of has one name and is
    # no link; else the run stops, naming it (never an icacls on it)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    if ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) {
        Die "$Path is a link (junction or symbolic link): remove it, then run this again"
    }
    $n = Get-LinkCount $Path
    if ($n -lt 0) { Die "${Path}: how many names (hard links) it has could not be read, so its permissions are not changed. Check it, then run this again" }
    if ($n -ne 1) { Die "$Path has $n names (hard links) in a folder $Who may change: its permissions would change its other names' file too. Remove that name, then run this again" }
}
function Write-Private([string]$Path, [string]$Text, [string]$Also = "", [string]$AlsoRights = "R") {
    # a file only administrators and SYSTEM can read; the value never goes to the console.
    # v0.181.347 (D60): -Also <SID>: and that account (the lanes account), with -AlsoRights;
    # a link (junction or symbolic link) at the path is refused, never written through.
    # v0.181.351 (A-L5): never readable by Users, not even for a moment: the file is made in a
    # new folder of C:\Foundry that only administrators and SYSTEM may open (no other account
    # writes in C:\Foundry), gets its own permissions there (owner administrators, nothing
    # inherited, administrators and SYSTEM full, -Also), then moves into place (a move on one
    # disk keeps them). A file already at the path is removed first; one made there meanwhile
    # stops the run (the move never replaces it)
    $dir = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    foreach ($x in $dir, $Path) {
        if ((Test-Path $x) -and ([IO.File]::GetAttributes($x) -band [IO.FileAttributes]::ReparsePoint)) {
            Die "$x is a link (junction or symbolic link): remove it, then run this again"
        }
    }
    $stage = Join-Path $Root (".new-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $stage -ErrorAction Stop | Out-Null
    try {
        & icacls $stage /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L | Out-Null
        Test-Exit "icacls $stage"
        $tmp = Join-Path $stage (Split-Path -Leaf $Path)
        $fs = New-Object IO.FileStream($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $b = $Utf8.GetBytes($Text); $fs.Write($b, 0, $b.Length) } finally { $fs.Dispose() }
        $grants = @("*S-1-5-32-544:(F)", "*S-1-5-18:(F)")
        if ($Also) { $grants += "*${Also}:($AlsoRights)" }
        & icacls $tmp /setowner "*S-1-5-32-544" /L | Out-Null
        Test-Exit "icacls $tmp /setowner"
        & icacls $tmp /inheritance:r /grant:r @grants /L | Out-Null
        Test-Exit "icacls $tmp"
        # v0.181.351 (code review): the folder too, again, right before the move (another
        # account that may empty it, as the lanes account in secrets\lane, could have made it
        # a junction since the check above)
        foreach ($x in $dir, $Path) {
            if ((Test-Path -LiteralPath $x) -and ([IO.File]::GetAttributes($x) -band [IO.FileAttributes]::ReparsePoint)) {
                Die "$x is a link (junction or symbolic link): remove it, then run this again"
            }
        }
        if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Force }
        try { [IO.File]::Move($tmp, $Path) } catch { Die "$Path could not be put in place ($($_.Exception.Message)): run this again" }
    } finally {
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
}
function Lock-Folder([string]$Path) {
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    & icacls $Path /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" "SYSTEM:(OI)(CI)F" /L | Out-Null
    Test-Exit "icacls $Path"
}
function Lock-AdminFolder([string]$Path) {
    # v0.181.351 (A-L10): a folder only administrators and SYSTEM may open (owner
    # administrators, nothing inherited; what is in it follows): the admin's own pulls of the
    # slot's secrets, so the elevated slot-secrets.py never reads a manifest another account wrote
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    if ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) {
        Die "$Path is a link (junction or symbolic link): remove it, then run this again"
    }
    & icacls $Path /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null
    Test-Exit "icacls $Path /setowner"
    & icacls $Path /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L | Out-Null
    Test-Exit "icacls $Path"
    if (Get-ChildItem -Force -LiteralPath $Path) {
        & icacls (Join-Path $Path "*") /reset /T /L /C /Q | Out-Null
        Test-Exit "icacls $Path\* /reset"
    }
}
function Limit-FileAccess([string]$Path, [string[]]$Allowed) {
    # v0.181.351: a file's own entries for any account not in $Allowed go (an earlier release
    # let the lanes account read the slot key); nothing inherited stays either (/L: never a
    # link's target). Returns the accounts (SIDs) that had an entry on it before, inherited or
    # its own, so the caller can say the file was readable by them (review: the slot key)
    if (-not (Test-Path -LiteralPath $Path)) { return @() }
    # a link, or a file with another name, is refused (never an icacls on it)
    Assert-OneName $Path
    $before = @((Get-Acl -LiteralPath $Path).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
                Where-Object { $_.AccessControlType -eq "Allow" } |
                ForEach-Object { $_.IdentityReference.Value } | Where-Object { $Allowed -notcontains $_ } | Select-Object -Unique)
    & icacls $Path /inheritance:r /L | Out-Null
    Test-Exit "icacls $Path /inheritance:r"
    $others = @((Get-Acl -LiteralPath $Path).GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]) |
                ForEach-Object { $_.IdentityReference.Value } | Where-Object { $Allowed -notcontains $_ } | Select-Object -Unique)
    foreach ($o in $others) {
        & icacls $Path /remove "*$o" /L /C /Q | Out-Null
        Test-Exit "icacls $Path /remove $o"
    }
    return $before
}
function Grant-AccountFolder([string]$Path, [string]$Sid, [string]$Who = "the lanes account", [switch]$FilesOnly) {
    # v0.181.351 (A-H1, A-H2): an account other than administrators writes below this folder,
    # never the folder itself: on it only list, read, add a file and add a folder (no DELETE, no
    # WRITE_DAC, no attributes), so it can neither replace the folder nor make it a junction;
    # below it Modify, by inheritance only. The link check right before, and /L on every icacls
    # (a link is acted on, never its target). Two calls: a second /grant:r for the same account
    # in one call would replace the first.
    # v0.181.354 (D62, B-07c): -FilesOnly (studio-slot\state, the checkout's marks): on the folder
    # itself only list, read and add a file (no folder either), Modify on the files below by
    # inheritance only. The account writes its marks there, so add-file stays on the folder; it
    # can neither delete it nor make it a junction (.foundry-keep keeps it from being empty)
    Assert-NoReparse $Path $Who
    if ($FilesOnly) {
        & icacls $Path /grant:r "*${Sid}:(RD,X,RA,REA,RC,S,WD)" /L | Out-Null
        Test-Exit "icacls $Path"
        & icacls $Path /grant "*${Sid}:(OI)(IO)M" /L | Out-Null
        Test-Exit "icacls $Path (files below)"
        return
    }
    & icacls $Path /grant:r "*${Sid}:(RD,X,RA,REA,RC,S,WD,AD)" /L | Out-Null
    Test-Exit "icacls $Path"
    & icacls $Path /grant "*${Sid}:(OI)(CI)(IO)M" /L | Out-Null
    Test-Exit "icacls $Path (below)"
}
function Close-AccountFolder([string]$Path, [string[]]$Keep, [string]$Who = "the lanes account") {
    # v0.181.354 (D62, A-M1): a folder that holds an owner's game source (the lane store and the
    # lanes' worktrees, the game copies, the checkout's marks, the Rokit home, the game mirrors)
    # inherits nothing from C:\Foundry: administrators and SYSTEM full, the accounts in $Keep
    # (their own entries, set by the caller) and nobody else, so Users' read goes and every other
    # account (a later owner's Studio account, any account but the lanes account) reads nothing
    # there: deny by default, no longer a deny entry for one account. Another account's own allow
    # entry on the folder goes too (deny entries stay: harmless). The link check right before
    # (the inherited entries below change with it), /L on each icacls
    Assert-NoReparse $Path $Who
    & icacls $Path /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L | Out-Null
    Test-Exit "icacls $Path /inheritance:r"
    $allowed = @("S-1-5-32-544", "S-1-5-18") + @($Keep | Where-Object { $_ })
    $others = @((Get-Acl -LiteralPath $Path).GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]) |
                Where-Object { $_.AccessControlType -eq "Allow" } |
                ForEach-Object { $_.IdentityReference.Value } | Where-Object { $allowed -notcontains $_ } | Select-Object -Unique)
    foreach ($o in $others) {
        & icacls $Path /remove:g "*$o" /L /C /Q | Out-Null
        Test-Exit "icacls $Path /remove:g $o"
    }
}
function Test-StandardAccount([string]$Name) {
    # v0.181.351 (A-L8): account-check.ps1's one line for the account ("standard", "admin: <group>"
    # or "unknown: <reason>"), run from this installer's copy ($AccountCheckPs1, kept equal to
    # contrib\studio-slot\windows\account-check.ps1 by a test) with Windows PowerShell by its full
    # path, in a private folder of this run; anything else counts as unknown
    $ps51 = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    if (-not (Test-Path -LiteralPath $ps51)) { return "unknown: no Windows PowerShell at $ps51" }
    $dir = Join-Path $env:TEMP ("foundry-account-check-" + [guid]::NewGuid().ToString("N"))
    Lock-Folder $dir
    $line = ""
    $lines = @()
    $rc = -1
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try {
        $f = Join-Path $dir "account-check.ps1"
        [IO.File]::WriteAllText($f, $AccountCheckPs1, $Utf8)
        Push-Location $dir
        try {
            $out = @(& $ps51 -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $f -User $Name 2>$null)
            $rc = $LASTEXITCODE
        } finally { Pop-Location }
        # exactly one line, as foundry-slot reads it (v0.181.351, review): a second line (a
        # warning, anything printed besides the verdict) makes it unknown
        $lines = @($out | ForEach-Object { ([string]$_ -replace '[\x00-\x1f\x7f]', ' ').Trim() } | Where-Object { $_ -ne "" })
        if ($lines.Count -eq 1) { $line = $lines[0] } else { $line = ""; $rc = -1 }
    } finally {
        $ErrorActionPreference = $old
        $global:LASTEXITCODE = 0
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($lines.Count -ne 1) { return "unknown: account-check.ps1 answered $($lines.Count) lines, not one" }
    if ($rc -eq 0 -and $line -eq "standard") { return "standard" }
    if ($rc -eq 3 -and $line -match '^admin: .+') { return $line }
    if ($rc -eq 4 -and $line -match '^unknown: .+') { return $line }
    return "unknown: account-check.ps1 answered '$line' (exit $rc)"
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
    # v0.181.351 (A-L8): account-check.ps1 (this file carries a copy; C:\Foundry\bin gets the
    # release's) reads every privileged local group by SID (Administrators, Power Users, the
    # operators groups, Backup Operators), and a group or an unresolved member in one counts as
    # a doubt; only "standard" passes
    $verdict = Test-StandardAccount $Name
    if ($verdict -match '^admin: ') { Die "${Opt}: '$Name' is an administrator ($verdict); $what as a standard account. Take it out of that group, or take that right from it and its groups (Local Security Policy), first" }
    if ($verdict -ne "standard") { Die "${Opt}: '$Name' could not be checked as a standard account ($verdict). Fix that, then run this again" }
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
function Assert-NoReparse([string]$Path, [string]$Who = "the lanes account") {
    # v0.181.347 (D60): no link (junction or symbolic link) anywhere under a folder the lanes
    # account may change, so this installer's icacls and writes there never follow one into
    # another account's files (walked here: never through a link; \\?\ paths, so a deep wally
    # Packages tree is read too). A folder that account made and shut administrators out of is
    # theirs again first (never through a link: /L).
    # v0.181.351 (review): and no file with more than one name (a hard link): /L does not help
    # there, and an elevated recursive icacls (an owner, a reset, an inherited entry) would
    # change the file behind every name. Such a file (or one whose names cannot be counted)
    # stops the run, naming it; nothing is changed on it
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $full = [IO.Path]::GetFullPath($Path)
    if (-not $full.StartsWith("\\?\")) { $full = "\\?\" + $full }
    $todo = New-Object System.Collections.Generic.Stack[System.IO.DirectoryInfo]
    $todo.Push((New-Object System.IO.DirectoryInfo $full))
    while ($todo.Count -gt 0) {
        $d = $todo.Pop()
        $show = $d.FullName.Substring(4)
        if ($d.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Die "$show is a link (junction or symbolic link) in a folder $Who may change: remove it, then run this again"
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
                Die "$($e.FullName.Substring(4)) is a link (junction or symbolic link) in a folder $Who may change: remove it, then run this again"
            }
            if ($e -is [IO.DirectoryInfo]) { $todo.Push($e); continue }
            $n = Get-LinkCount $e.FullName
            if ($n -lt 0) {
                Die "$($e.FullName.Substring(4)): how many names (hard links) it has could not be read, in a folder $Who may change. Check it, then run this again"
            }
            if ($n -ne 1) {
                Die "$($e.FullName.Substring(4)) has $n names (hard links) in a folder $Who may change: an icacls here would change its other names' file too. Remove that name, then run this again"
            }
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
    # v0.181.351 (A-H2): the link check again right before the grants, and /L on each
    Assert-NoReparse $Path
    # two calls: a second /grant:r for the same account in one call would replace the first
    & icacls $Path /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" `
        "*${Sid}:(CI)(RD,X,RA,REA,RC,S,WD)" /L | Out-Null
    Test-Exit "icacls $Path"
    & icacls $Path /grant "*${Sid}:(OI)(IO)M" /L | Out-Null
    Test-Exit "icacls $Path (files)"
    if (Get-ChildItem -Force $Path) {
        # v0.181.351 (review): the walk again right before the reset (no link, every file one
        # name: a reset of a hard link resets the file behind its other name too)
        Assert-NoReparse $Path
        & icacls (Join-Path $Path "*") /reset /T /L /C /Q | Out-Null
        Test-Exit "icacls $Path\* /reset"
    }
}
function Set-KeepFile([string]$Dir) {
    # v0.181.351 (review): a file in a folder another account writes below, owned by
    # administrators, inheriting nothing (administrators and SYSTEM full, Users read): that
    # account cannot remove it (no DELETE on it, no delete-child on the folder), so the folder is
    # never empty. An empty folder it may add files to could be made a junction to another
    # folder, which an elevated write or icacls would then follow. One already there as it should
    # be is kept (a rewrite removes it first, and the folder could be empty for that moment)
    $f = Join-Path $Dir ".foundry-keep"
    if (Test-Path -LiteralPath $f -PathType Leaf) {
        $keep = $false
        try {
            $acl = Get-Acl -LiteralPath $f
            $keep = ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -eq "S-1-5-32-544") -and
                    $acl.AreAccessRulesProtected -and
                    (@($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
                       Where-Object { @("S-1-5-32-544", "S-1-5-18", "S-1-5-32-545") -notcontains $_.IdentityReference.Value }).Count -eq 0) -and
                    -not ([IO.File]::GetAttributes($f) -band [IO.FileAttributes]::ReparsePoint) -and
                    ((Get-LinkCount $f) -eq 1)
        } catch { $keep = $false }
        if ($keep) { return }
    }
    Write-Private $f "Foundry keeps this folder from being empty (install\slot.ps1, v0.181.351). Do not remove it.`n" "S-1-5-32-545" "R"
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
    # when this slot has no foundry-slot (installed before v0.181.346). v0.181.354 (D62,
    # B-07a): it sees gates and reseeds (their busy markers) and this account's own processes,
    # never a lanes or Studio account's (a lane session, a Studio MCP session)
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
function Install-Rokit([string]$Version, [string]$Sha) {
    # v0.181.353 (D62): rokit.exe from the rojo-rbx/rokit release in C:\Foundry\tools, which only
    # administrators write (every account runs it). Its SHA-256 is pinned in install\pins.env
    # (GitHub's digest). The lanes account's tools and shims go in its Rokit home
    # (C:\Foundry\studio-slot\rokit, ROKIT_ROOT), which a change of user empties: nothing of it
    # lives in a profile any more (before, the owner installed Rokit in the lanes account)
    if ($Version -notmatch '^\d+\.\d+\.\d+$') { Die "install\pins.env: ROKIT_VERSION is not an exact version ($Version)" }
    if ($Sha -notmatch '^[0-9a-fA-F]{64}$') { Die "install\pins.env: no ROKIT_WINDOWS_SHA256" }
    $tools = Join-Path $Root "tools"
    New-Item -ItemType Directory -Force -Path $tools | Out-Null
    if ([IO.File]::GetAttributes($tools) -band [IO.FileAttributes]::ReparsePoint) {
        Die "$tools is a link (junction or symbolic link): remove it, then run this again"
    }
    $exe = Join-Path $tools "rokit.exe"
    $mark = Join-Path $tools ".rokit-version"
    if ((Test-Path -LiteralPath $exe) -and (Test-Path -LiteralPath $mark) -and
        ((Get-Content -Raw -Encoding UTF8 $mark).Trim() -eq "$Version $($Sha.ToLower())")) { return }
    $zip = "rokit-$Version-windows-x86_64.zip"
    $tmp = Join-Path $env:TEMP ("foundry-rokit-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force $tmp | Out-Null
    try {
        $file = Join-Path $tmp $zip
        Invoke-WebRequest -UseBasicParsing -OutFile $file "https://github.com/rojo-rbx/rokit/releases/download/v$Version/$zip"
        $got = (Get-FileHash -Algorithm SHA256 $file).Hash.ToLower()
        if ($got -ne $Sha.ToLower()) { Die "$zip has SHA-256 $got, not $($Sha.ToLower()): nothing installed" }
        Expand-Archive -Path $file -DestinationPath (Join-Path $tmp "x") -Force
        $found = Join-Path (Join-Path $tmp "x") "rokit.exe"
        if (-not (Test-Path -LiteralPath $found)) { Die "$zip holds no rokit.exe: nothing installed" }
        Copy-Item -Force -LiteralPath $found -Destination $exe
        [IO.File]::WriteAllText($mark, "$Version $($Sha.ToLower())`n", $Utf8)
        Ok "Rokit $Version from GitHub (SHA-256 checked) in $exe"
    } finally { Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue }
}
# v0.181.353 (D62, review): the same command as account-setup.ps1's (a test keeps them equal)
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
function Get-GameName([string]$Project) {
    # the game mirror's name (foundry_coordinator/slots.py game_repo_name)
    if (-not $Project -or $Project -ieq "animaluprising") { return "AnimalUprising" }
    return $Project
}
function Read-SlotJson([string]$Path) {
    # v0.181.354 (D62, gap 5): what an earlier run kept in slot.json (no secret), read only after
    # C:\Foundry's early lock and owner check, and every value taken from it checked before any
    # use: the router (an http(s) address: a host or [IPv6] and a port, no path), its certificate
    # fingerprint (SHA-256), the accounts named before (local account names) and their SIDs.
    # A value of another form stops the run, naming it (never used); a missing one is "". Other
    # keys (the slot, the project, the lanes keys file) are not taken here
    $out = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return $out }
    if ([IO.File]::GetAttributes($Path) -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) {
        Die "$Path is a link or a folder: remove it (-Router and -LanesUser name what it held), then run this again"
    }
    $j = $null
    # (an object only: PowerShell 7 would give a list's one item as if it were the object)
    try {
        $raw = [IO.File]::ReadAllText($Path, $Utf8).Trim([char]0xFEFF, " ", "`t", "`r", "`n")
        if ($raw.StartsWith("{")) { $j = $raw | ConvertFrom-Json }
    } catch { $j = $null }
    if ($j -isnot [System.Management.Automation.PSCustomObject]) {
        Die "$Path cannot be read (not a JSON object): remove it (-Router and -LanesUser name what it held), then run this again"
    }
    # v0.181.354 (fix A354-6): each form ends in \z, never $ (.NET's $ also matches before a
    # last newline, so "name`n" would pass)
    $acct = '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}\z'
    $sid = '^S-1-5-21-\d{1,10}-\d{1,10}-\d{1,10}-\d{1,10}\z'
    $rules = [ordered]@{
        router = '^https?://([A-Za-z0-9][A-Za-z0-9.-]{0,252}|\[[0-9A-Fa-f:.]{2,45}\])(:\d{1,5})?/?\z'
        fingerprint = '^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){31}\z'
        lanes_user = $acct; lanes_user_prev = $acct
        studio_user = $acct; studio_user_prev = $acct
        studio_sid = $sid; studio_sid_prev = $sid
    }
    foreach ($k in $rules.Keys) {
        $p = $j.PSObject.Properties[$k]
        if (-not $p -or $null -eq $p.Value -or ($p.Value -is [string] -and $p.Value -eq "")) { $out[$k] = ""; continue }
        if ($p.Value -isnot [string] -or $p.Value -cnotmatch $rules[$k]) {
            Die "${Path}: its $k is not of the expected form ('$(Format-Shown ([string]$p.Value))'): fix or remove it (-Router and -LanesUser name what it held), then run this again"
        }
        $out[$k] = [string]$p.Value
    }
    return $out
}
function Get-StudioChange([hashtable]$Known, $Studio) {
    # v0.181.354 (D62, A-M2): the Studio account an earlier run set up here and this run no
    # longer names (another account, the same name made again with a new SID, or none), as
    # @{ Name; Sid }; both "" when there is none. A change a stopped run left pending
    # (studio_user_prev, studio_sid_prev) comes first. A SID that is not recorded is looked up
    # by name ("" when the account is gone: nothing of it can be named then)
    $name = ""
    $sid = ""
    if ($Known.studio_user_prev -or $Known.studio_sid_prev) {
        $name = [string]$Known.studio_user_prev
        $sid = [string]$Known.studio_sid_prev
    } elseif ($Known.studio_user -or $Known.studio_sid) {
        $same = $false
        if ($Studio) {
            if ($Known.studio_sid) { $same = ($Known.studio_sid -eq $Studio.Sid) } else { $same = ($Known.studio_user -ieq $Studio.Name) }
        }
        if (-not $same) {
            $name = [string]$Known.studio_user
            $sid = [string]$Known.studio_sid
        }
    }
    if (-not $sid -and $name) {
        try { $sid = (New-Object Security.Principal.NTAccount($env:COMPUTERNAME, $name)).Translate([Security.Principal.SecurityIdentifier]).Value } catch { $sid = "" }
    }
    # named again (a change back before the clean-up ran): nothing to take away
    if ($Studio -and $sid -and $sid -eq $Studio.Sid) { $name = ""; $sid = "" }
    return @{ Name = $name; Sid = $sid }
}
function Get-LocalAccountName([string]$Sid) {
    # v0.181.354 (D62, A-M2): the name of this PC's own account with that SID ("" when no
    # account of this PC has it now: one removed, or a name made again has another SID)
    if (-not $Sid) { return "" }
    try { $n = (New-Object Security.Principal.SecurityIdentifier $Sid).Translate([Security.Principal.NTAccount]).Value } catch { return "" }
    $p = $n.Split("\")
    if ($p.Count -ne 2 -or $p[0] -ne $env:COMPUTERNAME -or -not $p[1]) { return "" }
    return $p[1]
}
function Get-RouterFromClient {
    # a slot installed before slot.json: this account's own client.toml names the router (in
    # its profile, never in C:\Foundry); else asked for
    $r = ""
    $toml = Join-Path $cfgDir "client.toml"
    if (Test-Path -LiteralPath $toml) {
        $m = Select-String -LiteralPath $toml -Pattern '^backend_url\s*=\s*"([^"]+)"' | Select-Object -First 1
        if ($m) { $r = $m.Matches[0].Groups[1].Value }
    }
    if (-not $r) {
        # v0.181.355 (slot upgrade): nothing is asked in an unattended run
        if ($Unattended) { Die "the router's address (no -Router, and neither slot.json nor client.toml names it) needs an answer: run install\slot.ps1 -Repair by hand" }
        $r = Read-Host "Foundry router address (e.g. http://192.168.0.10:11435)"
    }
    return [string]$r
}
function Read-SecretCode([string]$Prompt) {
    # v0.181.354 (D62, A-L9): a code typed in without echo; the unmanaged copy (the BSTR) is
    # zeroed and freed whatever happens. v0.181.355 (slot upgrade): nothing is asked in an
    # unattended run
    if ($Unattended) { Die "the question '$Prompt' needs an answer: run install\slot.ps1 -Repair by hand" }
    $s = Read-Host $Prompt -AsSecureString
    $bstr = [IntPtr]::Zero
    try {
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    } finally {
        if ($bstr -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
        $s.Dispose()
    }
}
function Select-PubKeys([string]$Json) {
    # v0.181.354 (D62, A-L7): the workstation keys from the router's answer that the SYSTEM key
    # sync would keep too: install\slot-keys-win.py's PUBKEY_PATTERN ($PubKeyPattern, kept equal
    # by a test), case-sensitive, on the trimmed text. Anything else (a key with a line break in
    # it, an object, a number) is dropped, so no line is ever written unmarked
    $out = @()
    if (-not $Json) { return $out }
    # (foreach over what ConvertFrom-Json gives: Windows PowerShell 5.1 passes a JSON list as one
    # object, which @() would wrap again)
    $parsed = $Json | ConvertFrom-Json
    foreach ($k in $parsed) {
        if ($k -isnot [string]) { continue }
        $t = $k.Trim()
        if ([regex]::IsMatch($t, $PubKeyPattern)) { $out += $t }
    }
    return $out
}
function Start-SlotLockBeat([string]$Dir, [string]$Key, [int]$Seconds) {
    # v0.181.354 (D62, A-L1): the lock folder touched every $Seconds while this run holds it (a
    # background runspace; foundry-slot's lock_beat): one untouched for 15 minutes counts as
    # left by a holder that died, and pip, npm and the owner walk may take longer. It stops by
    # itself once the folder holds another token
    $beat = [powershell]::Create()
    [void]$beat.AddScript({
        param($d, $k, $s)
        while ($true) {
            Start-Sleep -Seconds $s
            try { if ([IO.File]::ReadAllText([IO.Path]::Combine($d, "owner")) -ne $k) { return } } catch { return }
            try { [IO.Directory]::SetLastWriteTimeUtc($d, [DateTime]::UtcNow) } catch { }
        }
    }).AddArgument($Dir).AddArgument($Key).AddArgument($Seconds)
    [void]$beat.BeginInvoke()
    return $beat
}
# the slot's client tasks this run stopped to move Foundry: a run that stops before it has
# started them again starts them in its finally, so a failed upgrade never leaves the slot off
$StoppedTasks = New-Object System.Collections.ArrayList
function Start-StoppedTasks {
    foreach ($t in @($StoppedTasks)) {
        Start-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
        Warn "this run did not finish: the task '$t', stopped for the move, was started again"
    }
    $StoppedTasks.Clear()
}
function Enter-SlotLock([int]$Wait = 300, [int]$Beat = 60) {
    # v0.181.354 (D62, A-L1): the slot lock foundry-slot reseed and the gate take
    # (<slot root>\.slot.lock.d: an atomic mkdir holding an owner token, as slots.py's
    # _mkdir_lock and foundry-slot's take_lock), held for the release move and the client
    # restarts, so no gate and no reseed starts between the idle check and the restarts. A lock
    # untouched for 15 minutes was left by a holder that died: renamed away (one rename wins),
    # removed when it still holds the token read before and is still that old, else put back.
    # $true when held (Exit-SlotLock lets it go); $false when another holder kept it $Wait
    # seconds
    if (-not ('FoundrySlotLock' -as [type])) {
        Add-Type -TypeDefinition @'
#pragma warning disable 169, 414, 649
using System;
using System.Runtime.InteropServices;
public static class FoundrySlotLock {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CreateDirectoryW(string name, IntPtr security);
    // one CreateDirectory: fails when the folder is there (never "made or found")
    public static bool Make(string path) { return CreateDirectoryW(path, IntPtr.Zero); }
}
'@
    }
    $dir = Join-Path $slotDir ".slot.lock.d"
    $key = "slot.ps1.$PID." + [guid]::NewGuid().ToString("N").Substring(0, 12)
    for ($n = 0; ; $n++) {
        if ([FoundrySlotLock]::Make($dir)) {
            [IO.File]::WriteAllText((Join-Path $dir "owner"), $key, $Utf8)
            $script:SlotLock = @{ Dir = $dir; Key = $key; Beat = (Start-SlotLockBeat $dir $key $Beat) }
            return $true
        }
        if ($n -ge $Wait) { return $false }
        if (-not (Test-Path -LiteralPath $dir -PathType Container)) { continue }
        $age = ([DateTime]::UtcNow - [IO.Directory]::GetLastWriteTimeUtc($dir)).TotalSeconds
        if ($age -gt 900) {
            $o = ""
            try { $o = [IO.File]::ReadAllText((Join-Path $dir "owner")) } catch { $o = "" }
            $x = "$dir.stale.$key"
            try { [IO.Directory]::Move($dir, $x) } catch { continue }
            $o2 = ""
            try { $o2 = [IO.File]::ReadAllText((Join-Path $x "owner")) } catch { $o2 = "" }
            $age2 = ([DateTime]::UtcNow - [IO.Directory]::GetLastWriteTimeUtc($x)).TotalSeconds
            if ($o2 -eq $o -and $age2 -gt 900) { Remove-Item -LiteralPath $x -Recurse -Force -ErrorAction SilentlyContinue }
            else { try { [IO.Directory]::Move($x, $dir) } catch { } }
            continue
        }
        Start-Sleep -Seconds 1
    }
}
function Exit-SlotLock {
    # v0.181.354 (D62, A-L1): the slot lock let go (only while it holds this run's token);
    # nothing when this run holds none. Called again in the run's finally
    $l = $script:SlotLock
    if (-not $l) { return }
    $script:SlotLock = $null
    try { $l.Beat.Stop(); $l.Beat.Dispose() } catch { }
    if (-not (Test-Path -LiteralPath $l.Dir)) { return }
    try {
        if ([IO.File]::ReadAllText((Join-Path $l.Dir "owner")) -eq $l.Key) { Remove-Item -LiteralPath $l.Dir -Recurse -Force }
    } catch {
        Warn "the slot lock $($l.Dir) was not let go ($($_.Exception.Message)): it counts as left after 15 minutes untouched"
    }
}

# v0.181.356 (sums): the router's copy of this installer, and the pins.env that comes with it,
# are checked against the release's published SHA256SUMS ("<sha256>  <repo path>", B11's rule,
# as workstation.ps1) before the copy runs: a mismatch stops, nothing changed. A line matches by
# its full repo path. install/slot.ps1 is in SHA256SUMS from v0.181.356 on ($SlotSumsFrom),
# install/pins.env from v0.181.300 on ($SumsFrom): from there a missing line or no SHA256SUMS
# read stops, unless FOUNDRY_SETUP_SHA256=<hex> pins the installer or FOUNDRY_ALLOW_UNVERIFIED=1
# lets it through. Under -Unattended (the slot's self-upgrade) both are ignored: it never runs
# a copy unverified. An older release has no line: warn and run, as before (by hand only: an
# unattended run stops, since it never runs an unchecked installer).
$SumsFrom = [version]"0.181.300"
$SlotSumsFrom = [version]"0.181.356"
# D66: the release key, and the first release that must be signed (v0.181.365). It is never taken from the environment.
$ReleaseSigners = @("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIERk8LVDH+fvBkYNt88uG1WJ9ZsQt5TZmqnfEM69L84V foundry-release")
$SigsFrom = "0.181.365"
function Test-SumsSignature([string]$Release, [byte[]]$Sums, [switch]$Unattended, [switch]$Read) {
    # D66 (v0.181.358, the same text in workstation.ps1 and slot.ps1). No key pinned: nothing
    # fetched, nothing printed. Once a release key is pinned, a release from $SigsFrom on must sign
    # its SHA256SUMS (SHA256SUMS.sig, checked with ssh-keygen -Y verify on the exact bytes read),
    # and the signed text must name the release (@release  <n.n.n>, @file  SHA256SUMS). A bad
    # signature or a missing line always stops. A release before $SigsFrom, no .sig, one that
    # cannot be read, or no ssh-keygen that can verify stops too, unless FOUNDRY_ALLOW_UNVERIFIED=1
    # by hand. Never under -Unattended: there a .sig not there yet or unreadable is exit 12 (the
    # upgrade waits), the rest exit 1. -Read: SHA256SUMS was read (else only the release's age is
    # checked here, and the older rules decide). $true: verified.
    $keys = @($ReleaseSigners | Where-Object { ([string]$_).Trim() })
    if ($keys.Count -eq 0) { return $false }      # a key pinned with no $SigsFrom checks every release
    if ($Release -cnotmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') {
        Die "the release '$($Release -replace '[^\x20-\x7e]', '?')' is not a release number (n.n.n): stopped, nothing changed"
    }
    $byHand = (-not $Unattended -and $env:FOUNDRY_ALLOW_UNVERIFIED -eq "1")
    $loud = "!!! FOUNDRY_ALLOW_UNVERIFIED=1 uses it anyway on GitHub's TLS alone"
    if ($SigsFrom -and ([version]$Release) -lt ([version]$SigsFrom)) {
        # pinned, and a release before the first signed one: not signed (a downgrade)
        if ($byHand) {
            Warn "!!! v$Release's SHA256SUMS is NOT VERIFIED: releases before v$SigsFrom are not signed, and"
            Warn $loud
            return $false
        }
        if ($Unattended) {
            Die "v$Release is older than v${SigsFrom}, the first release signed by the release key: stopped, nothing changed (an unattended run never runs an unchecked installer: run install\slot.ps1 -Repair by hand)"
        }
        Die ("v$Release is older than v${SigsFrom}, the first release signed by the release key: stopped, " +
             "nothing changed. Run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
    }
    if (-not $Read) { return $false }
    $writeNew = {
        # a new file only (CreateNew: never one that is already there)
        param([string]$Path, [byte[]]$Bytes)
        $f = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $f.Write($Bytes, 0, $Bytes.Length) } finally { $f.Dispose() }
    }
    $tmp = Join-Path ([IO.Path]::GetTempPath()) ("foundry-sig-" + [guid]::NewGuid().ToString("N"))
    try {
        # a private folder, made with its rights: SYSTEM, Administrators and this account, nothing
        # inherited
        if (Test-Path -LiteralPath $tmp) { Die "the temporary folder $tmp is already there: stopped, nothing changed" }
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        foreach ($sid in @((New-Object System.Security.Principal.SecurityIdentifier "S-1-5-18"),
                           (New-Object System.Security.Principal.SecurityIdentifier "S-1-5-32-544"),
                           [System.Security.Principal.WindowsIdentity]::GetCurrent().User)) {
            $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($sid, "FullControl",
                "ContainerInherit,ObjectInherit", "None", "Allow")))
        }
        if ([IO.Directory].GetMethod("CreateDirectory", [Type[]]@([string], [System.Security.AccessControl.DirectorySecurity]))) {
            [void][IO.Directory]::CreateDirectory($tmp, $acl)
        } else {
            [void][System.IO.FileSystemAclExtensions]::Create((New-Object System.IO.DirectoryInfo $tmp), $acl)
        }
        $sig = Join-Path $tmp "SHA256SUMS.sig"
        $why = ""
        if ($null -eq $Sums) { $why = "unread" }
        else {
            try {
                $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 20 `
                    "https://github.com/Vipast82/foundry-router/releases/download/v$Release/SHA256SUMS.sig"
                $b = $r.Content
                if ($b -isnot [byte[]]) {
                    if ($r.RawContentStream) { $b = $r.RawContentStream.ToArray() } else { $b = $null }
                }
                if ($null -eq $b) { $why = "unread" } else { & $writeNew $sig ([byte[]]$b) }
            } catch {
                $code = 0
                try { $code = [int]$_.Exception.Response.StatusCode } catch { $code = 0 }
                if ($code -eq 404) { $why = "missing" } else { $why = "unread" }
            }
        }
        if ($why) {
            if ($why -eq "missing") { $what = "is not signed (no SHA256SUMS.sig)" }
            else { $what = "has a signature (SHA256SUMS.sig) that could not be read" }
            if ($byHand) {
                Warn "!!! v$Release's SHA256SUMS is NOT VERIFIED: it $what, and"
                Warn $loud
                return $false
            }
            if ($Unattended) {
                # not there yet or unreadable: the .sig may still be uploading, so the upgrade waits
                Write-Host ("`nX v$Release's SHA256SUMS.sig could not be read yet (a release's files appear a few minutes " +
                            "after its tag): the slot's upgrade tries again later, or run install\slot.ps1 -Repair by hand") -ForegroundColor Red
                exit 12
            }
            Die ("v$Release's SHA256SUMS ${what}: stopped, nothing changed. Try again in a few minutes " +
                 "(a release's files appear a few minutes after its tag), or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
        }
        $kg = Find-SshKeygen
        if (-not $kg) {
            $tool = ("no ssh-keygen with -Y verify was found (it needs OpenSSH 8.1 or newer: Windows 11 or a " +
                     "recent Windows 10 has it in System32\OpenSSH; or Git for Windows)")
            if ($byHand) {
                Warn "!!! v$Release's SHA256SUMS is NOT VERIFIED: $tool, and"
                Warn $loud
                return $false
            }
            if ($Unattended) {
                Die "cannot check v$Release's SHA256SUMS signature: ${tool}. Stopped, nothing changed: install one, then run install\slot.ps1 -Repair by hand"
            }
            Die "cannot check v$Release's SHA256SUMS signature: ${tool}. Stopped, nothing changed: install one, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
        }
        $lines = @()
        foreach ($k in $keys) {
            if (([string]$k).Trim() -match '^(ssh-ed25519) ([A-Za-z0-9+/]+={0,2})(\s.*)?$') {
                $lines += 'foundry-release namespaces="foundry-release" ' + $Matches[1] + ' ' + $Matches[2]
            } else { Die "a pinned release key is not an ssh-ed25519 public key: stopped, nothing changed" }
        }
        $allowed = Join-Path $tmp "allowed_signers"
        & $writeNew $allowed ([Text.Encoding]::ASCII.GetBytes(($lines -join "`n") + "`n"))
        $res = Invoke-Fed $kg ('-Y verify -f "' + $allowed + '" -I foundry-release -n foundry-release -s "' + $sig + '"') $Sums
        if ([int]$res[0] -ne 0) {
            Die "v$Release's SHA256SUMS does not verify against its signature by the release key (SHA256SUMS.sig): stopped, nothing changed"
        }
        # the signed text must name this release and this file (a signed SHA256SUMS of another
        # release, or another signed file, never passes)
        $signed = @(([Text.Encoding]::ASCII.GetString($Sums) -split "`n") | ForEach-Object { $_.TrimEnd("`r") })
        $rel = @($signed | Where-Object { $_.StartsWith("@release") })
        $fil = @($signed | Where-Object { $_.StartsWith("@file") })
        if ($rel.Count -ne 1 -or $rel[0] -cne "@release  $Release" -or $fil.Count -ne 1 -or $fil[0] -cne "@file  SHA256SUMS") {
            Die "v$Release's SHA256SUMS is signed, but its signed lines do not name it (@release  $Release and @file  SHA256SUMS): stopped, nothing changed"
        }
        Ok "v$Release's SHA256SUMS is signed by the release key"
        return $true
    } finally {
        Remove-Item -Recurse -Force -LiteralPath $tmp -ErrorAction SilentlyContinue
    }
}
function Invoke-Fed([string]$Exe, [string]$ArgLine, [byte[]]$In, [hashtable]$Vars, [string]$Dir, [int]$TimeoutMs = 60000) {
    # a program with the exact bytes $In on its standard input, $Vars in its environment alone,
    # started in $Dir: @(exit code, its output and errors, its output, its errors)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = $ArgLine
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = $psi.StandardErrorEncoding = New-Object System.Text.UTF8Encoding($false)
    if ($Dir) { $psi.WorkingDirectory = $Dir }
    if ($Vars) { foreach ($k in $Vars.Keys) { $psi.EnvironmentVariables[[string]$k] = [string]$Vars[$k] } }
    # in a UTF-8 console (chcp 65001) PowerShell 5.1 would write a byte-order mark before $In
    $was = $null
    try {
        if ([Console]::InputEncoding.GetPreamble().Length) {
            $was = [Console]::InputEncoding
            [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
        }
    } catch { }
    try { $p = [Diagnostics.Process]::Start($psi) }
    finally { if ($was) { try { [Console]::InputEncoding = $was } catch { } } }
    $o = $p.StandardOutput.ReadToEndAsync()
    $e = $p.StandardError.ReadToEndAsync()
    try { if ($In) { $p.StandardInput.BaseStream.Write($In, 0, $In.Length) }; $p.StandardInput.Close() } catch { }
    if (-not $p.WaitForExit($TimeoutMs)) { try { $p.Kill() } catch { }; return @(-1, "timed out", "", "timed out") }
    $p.WaitForExit()
    return @($p.ExitCode, ([string]$o.Result + [string]$e.Result), [string]$o.Result, [string]$e.Result)
}
function Find-SshKeygen {
    # ssh-keygen: never from PATH (this may run elevated). Windows' own OpenSSH client, then Git
    # for Windows', then OpenSSH in Program Files: the first that knows -Y verify (OpenSSH 8.1
    # on; Windows 10's inbox 7.7 does not); "" when none does
    $cands = @(([Environment]::SystemDirectory + "\OpenSSH\ssh-keygen.exe"))
    if ($env:ProgramFiles) {
        $cands += @(($env:ProgramFiles + "\Git\usr\bin\ssh-keygen.exe"), ($env:ProgramFiles + "\OpenSSH\ssh-keygen.exe"))
    }
    foreach ($cand in $cands) {
        if (-not (Test-Path -LiteralPath $cand -PathType Leaf)) { continue }
        try {
            $probe = Invoke-Fed $cand "-Y verify" $null
            if ([string]$probe[1] -match "verify" -and [string]$probe[1] -notmatch "unknown option|illegal option") { return $cand }
        } catch { }
    }
    return ""
}
function Read-ReleaseSources([string]$Release, [string]$List, [bool]$Trusted, [string]$Left = "", [switch]$Unattended) {
    # v0.181.363 (phase 8 R5b, the same text in workstation.ps1 and slot.ps1): Foundry at
    # v$Release from the router's release sources ($List: release_sources of its answer, JSON),
    # read and checked by install\release-fetch.py ($ReleaseFetch) into this run's private
    # folder ($work). Returns that repository's file:// address for git, or "" when there is
    # nothing to do (GitHub's default repository only and no release key pinned: $Repo is used as
    # before). $Trusted: the answer was read over https with the router's certificate pinned,
    # confirmed in this run, or trusted. Anything else stops the run here: exit 1, or 12 under -Unattended
    # when trying again later may help (the slot's upgrade waits, as for an unread SHA256SUMS).
    # $Left: what this run changed before, said on a stop. The list may hold a read token: it
    # goes to the program's standard input only, never into an argument, a file or a message
    if ($Release -cnotmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') {
        Die "the router's release is not a release number (n.n.n): '$(Format-Shown $Release)'. Stopped, nothing fetched"
    }
    $launcher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $launcher) { Die "py (Python 3.12) was not found: stopped, nothing fetched" }
    $file = Join-Path $work "release-fetch.py"
    $dest = Join-Path $work "release.git"
    [IO.File]::WriteAllText($file, $ReleaseFetch + "`n", (New-Object System.Text.UTF8Encoding($false)))
    # this call's environment only: the release keys of this script (never the caller's), the
    # ssh-keygen found by its full path, and its temporary files inside $work too
    $keys = @($ReleaseSigners | Where-Object { ([string]$_).Trim() })
    $vars = @{ RELEASE_SIGNERS = ($keys -join "`n"); SIGS_FROM = $SigsFrom; SSH_KEYGEN = ""
               TMPDIR = $work; TEMP = $work; TMP = $work }
    if ($keys.Count -gt 0) {
        $vars.SSH_KEYGEN = Find-SshKeygen
        # none found: a name that is not there, so the check stops and PATH is never searched
        if (-not $vars.SSH_KEYGEN) { $vars.SSH_KEYGEN = Join-Path $work "no-ssh-keygen.exe" }
    }
    if ($Unattended) { $vars.FOUNDRY_ALLOW_UNVERIFIED = "" }      # never unverified there
    if (-not $List) { $List = "{}" }
    $read = $(if ($Trusted) { "yes" } else { "no" })
    $r = Invoke-Fed $launcher.Path ('-3.12 "' + $file + '" ' + $Release + ' "' + $dest + '" ' + $read) `
        ([Text.Encoding]::UTF8.GetBytes($List)) $vars $work -1
    $rc = [int]$r[0]
    # its lines as this script's own ("!", a check mark), printable ASCII only
    foreach ($ln in ([string]$r[2] -split "`r?`n")) {
        if (-not $ln.Trim()) { continue }
        $mark = $ln.TrimStart()[0]
        $t = $ln.TrimStart().Substring(1).Trim() -replace '[^\x20-\x7e]', '?'
        if ($mark -eq '!') { Warn $t } elseif ([int]$mark -eq 0x2713) { Ok $t }
        else { Warn ($ln.Trim() -replace '[^\x20-\x7e]', '?') }
    }
    if ($rc -eq 10) { return "" }
    if ($rc -eq 0 -and (Test-Path -LiteralPath (Join-Path $dest "HEAD"))) {
        # git decodes %XX in an address; with file:///C:/ it finds no folder with a ' in its name
        return "file://" + $dest.Replace("\", "/").Replace("%", "%25")
    }
    $errs = @(([string]$r[3] -split "`r?`n") | Where-Object { $_.Trim() })
    $why = $(if ($errs.Count) { $errs[-1].Trim() } else { "" })
    if ($why -and [int]$why[0] -eq 0x2717) { $why = $why.Substring(1).Trim() }
    else { $why = "Foundry v$Release could not be read from the router's release sources (exit $rc) $why".Trim() + ": stopped, nothing changed" }
    $why = $why -replace '[^\x20-\x7e]', '?'
    if ($Left) { Warn $Left }
    if ($rc -eq 12 -and $Unattended) {
        Write-Host "`nX $why" -ForegroundColor Red
        exit 12
    }
    Die $why
}
$script:SumsText = $null
$script:SumsRead = $false
function Get-ReleaseSums([string]$Release) {
    # read once per run (20 s); "" when it cannot be read ($script:SumsRead tells an empty file apart)
    if ($null -eq $script:SumsText) {
        $raw = $null
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 20 `
                "https://github.com/Vipast82/foundry-router/releases/download/v$Release/SHA256SUMS"
            $s = $r.Content
            # v0.181.358 (D66): the exact bytes are kept for the signature check (Windows
            # PowerShell 5.1 gives the answer as text; its RawContentStream holds the bytes)
            if ($s -is [byte[]]) { $raw = [byte[]]$s; $s = [Text.Encoding]::ASCII.GetString($s) }
            elseif ($r.RawContentStream) { $raw = $r.RawContentStream.ToArray() }
            $script:SumsText = [string]$s
            $script:SumsRead = $true
        } catch { $script:SumsText = "" }
        # v0.181.358 (D66): once a release key is pinned, the SHA256SUMS read must carry its good
        # signature (and a release before the first signed one stops, read or not). Outside the
        # try: a stop is a stop. The text parsed is then the verified bytes'
        if (Test-SumsSignature $Release $raw -Unattended:$Unattended -Read:$script:SumsRead) {
            $script:SumsText = [Text.Encoding]::ASCII.GetString($raw)
        }
    }
    return $script:SumsText
}
function Exit-SumsUnread([string]$Release) {
    # v0.181.356 (fix F2): an unattended run whose SHA256SUMS could not be read stops with exit 12
    # (not 1: the slot's upgrade tries again later), Die's line, and no FOUNDRY_SETUP_SHA256 or
    # FOUNDRY_ALLOW_UNVERIFIED (ignored there). As Die, exit runs the run's finally (the lock, $work)
    Write-Host ("`nX v$Release's SHA256SUMS could not be read yet (a release's files appear a few minutes " +
                "after its tag): the slot's upgrade tries again later, or run install\slot.ps1 -Repair by hand") -ForegroundColor Red
    exit 12
}
function Test-ReleaseAtLeast([string]$Release, [version]$Min) {
    # v0.181.358: a value that is not a release number (n.n.n) stops; it is never read as older
    if ($Release -cnotmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') {
        Die "the router's release is not a release number (n.n.n): '$(Format-Shown $Release)'. Stopped, nothing changed"
    }
    return ([version]$Release) -ge $Min
}
function Test-PublishedHash([string]$File, [string]$Release, [string]$Path, [version]$From, [string]$Pinned = "") {
    # v0.181.356 (sums): -Unattended takes no pin and no FOUNDRY_ALLOW_UNVERIFIED
    $want = ""
    if (-not $Unattended) { $want = ([string]$Pinned).Trim() }
    if (-not $want) {
        $name = [regex]::Escape($Path)
        foreach ($ln in ((Get-ReleaseSums $Release) -split "`n")) {
            if ($ln -cmatch "^([0-9a-fA-F]{64})\s+\*?$name\s*$") { $want = $Matches[1]; break }
        }
    }
    if (-not $want) {
        if (Test-ReleaseAtLeast $Release $From) {
            if (-not $Unattended -and $env:FOUNDRY_ALLOW_UNVERIFIED -eq "1") {
                if ($script:SumsRead) { $why = "its SHA256SUMS has no line for it" } else { $why = "its SHA256SUMS could not be read" }
                Warn "!!! v$Release's $Path is NOT VERIFIED: $why, and"
                Warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 uses it anyway on GitHub's TLS alone"
                return
            }
            # v0.181.356 (fix F2): unattended and SHA256SUMS not read: exit 12 (a line missing from a
            # SHA256SUMS that was read stays exit 1, below)
            if ($Unattended -and -not $script:SumsRead) { Exit-SumsUnread $Release }
            if ($script:SumsRead) {
                # v0.181.356 (fix): read, with no line for this file: its own text, and under
                # -Unattended no pin or FOUNDRY_ALLOW_UNVERIFIED named (it takes neither)
                if ($Unattended) {
                    Die "v$Release's SHA256SUMS has no line for ${Path}: stopped, nothing changed (an unattended run never runs an unchecked installer: run install\slot.ps1 -Repair by hand)"
                }
                if ($Path -ne "install/slot.ps1") {
                    # pins.env takes no pin: only FOUNDRY_ALLOW_UNVERIFIED gets past it
                    Die "v$Release's SHA256SUMS has no line for ${Path}: stopped, nothing changed. Run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
                }
                Die ("v$Release's SHA256SUMS has no line for ${Path}: stopped, nothing changed. " +
                     "Pin the installer's hash with FOUNDRY_SETUP_SHA256=<hex>, or run unverified with " +
                     "FOUNDRY_ALLOW_UNVERIFIED=1")
            }
            Die ("cannot read v$Release's SHA256SUMS to check its ${Path}: stopped, nothing changed. " +
                 "Try again in a few minutes (a release's files appear a few minutes after its tag), " +
                 "pin the installer's hash with FOUNDRY_SETUP_SHA256=<hex>, or run unverified with " +
                 "FOUNDRY_ALLOW_UNVERIFIED=1")
        }
        if ($Unattended) {
            Die "v$Release publishes no SHA-256 for $Path (releases before v$From): an unattended run never runs an unchecked installer (run install\slot.ps1 -Repair by hand)"
        }
        if (-not $script:SumsRead -and (Test-ReleaseAtLeast $Release $SumsFrom)) {
            # v0.181.356 (fix F6): a release with a SHA256SUMS (v0.181.300 on) whose file was not read
            Warn "v$Release's SHA256SUMS could not be read, and releases before v$From publish no SHA-256 for ${Path}: using it on GitHub's TLS alone"
            return
        }
        Warn "v$Release publishes no SHA-256 for $Path (releases before v$From): using it on GitHub's TLS alone"
        return
    }
    $got = (Get-FileHash -Algorithm SHA256 -LiteralPath $File).Hash
    if ($got.ToLower() -ne $want.ToLower()) {
        Remove-Item -Force -LiteralPath $File -ErrorAction SilentlyContinue
        Die "v$Release's $Path has SHA-256 $got, not the published ${want}: stopped, nothing changed"
    }
    Ok "v$Release's $Path matches its published SHA-256"
}
function Test-PublishedPins([string]$File, [string]$Release) {
    # the router's copy reads the pins.env beside it, and its values pick winget versions and
    # pinned SHA-256s: checked first
    if (-not (Test-Path -LiteralPath $File)) { return }
    if (-not (Get-ReleaseSums $Release) -and (Test-ReleaseAtLeast $Release $SumsFrom)) {
        # no SHA256SUMS and the installer let through (FOUNDRY_SETUP_SHA256, FOUNDRY_ALLOW_UNVERIFIED
        # or a release before v0.181.356): the copy reads its own pins
        Remove-Item -Force -LiteralPath $File
        Warn "v$Release's pins.env could not be checked: left out"
        return
    }
    Test-PublishedHash $File $Release "install/pins.env" $SumsFrom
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
# v0.181.354 (D62, A-L7): the one form of a workstation key, install\slot-keys-win.py's
# PUBKEY_PATTERN (the SYSTEM key sync's; a test keeps the two equal): this installer runs
# before C:\Foundry\app (and so that file) is there
$PubKeyPattern = '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh\.com) [A-Za-z0-9+/=]{40,}( [^\r\n]{0,200})?$'
# v0.181.351 (A-M5): pip itself and the Foundry Client's own dependencies at exact versions; the
# release's requirements.txt lines with an exact version are read over these at install time
# (step 4). tomli-w, psutil and msgpack are the slot image's (contrib/studio-slot/Dockerfile: a
# test keeps them equal); the others are the ones this release was checked with
$PipVersion = "26.2.1"
$PipPins = [ordered]@{ "mcp" = "1.30.0"; "keyring" = "25.7.0"; "pystray" = "0.19.5"; "pillow" = "12.3.0";
                       "tomli-w" = "1.2.0"; "msgpack" = "1.2.3"; "psutil" = "7.2.2" }

# v0.181.351 (A-L8): a copy of contrib\studio-slot\windows\account-check.ps1 (a test keeps the two
# the same), run before anything changes (Test-StandardAccount): the router's release, and so
# its checkout, is not known yet then. C:\Foundry\bin gets the release's own file (step 5)
$AccountCheckPs1 = @'
# account-check.ps1 (v0.181.351): is a local Windows account a standard account? Read only: it
# changes no account and no ACL, and prints no secret.
#
#   account-check.ps1 -User <name>
#
# Prints exactly one line and exits:
#   standard                      0  a local, enabled account in none of the privileged groups,
#                                    holding none of the rights below
#   admin: <group>                3  the account itself is a member of <group>
#   admin: right <name>           3  the account holds that right, itself or through a group it
#                                    carries ("admin: right <name> through <group>")
#   unknown: <reason>             4  it could not be ruled out: the account is missing, not
#                                    local or disabled ("unknown: disabled"), a group or the
#                                    rights could not be read, or a group holds a member that is
#                                    a group (a local group, a well-known group such as Everyone,
#                                    Authenticated Users, INTERACTIVE or Users, a domain group) or
#                                    a member that cannot be resolved: "unknown: <group> holds
#                                    <member>" (membership through it cannot be ruled out)
# The privileged local groups, read by their well-known SID (their names differ by language):
# Administrators S-1-5-32-544, Power Users -547, Account Operators -548, Server Operators -549,
# Print Operators -550, Backup Operators -551, Hyper-V Administrators -578, Storage Replica
# Administrators -582. A group this PC does not have (the operators groups exist only on a domain
# controller) has no members. Members are read through ADSI, with Get-LocalGroupMember when ADSI
# fails.
# The rights (read through the LSA, LsaEnumerateAccountRights, for the account itself and for
# every group it carries: Everyone, Authenticated Users, INTERACTIVE, BATCH, NETWORK and the other
# groups a sign-in adds, and every local group holding one of those or the account): SeImpersonate,
# SeBackup, SeRestore, SeDebug, SeTakeOwnership, SeLoadDriver, SeManageVolume, SeTcb,
# SeCreateToken, SeAssignPrimaryToken and SeRelabel. Any of them makes the account as strong as an
# administrator.
# install\slot.ps1 refuses -LanesUser and -StudioUser unless this says "standard" (it carries a
# copy of this file: tests keep the two the same); `foundry-slot status` prints its line for the
# lanes account, and the coordinator gives a Windows slot lane work only while it says
# "standard". Windows PowerShell 5.1 or PowerShell 7.
param([string]$User = "")
$ErrorActionPreference = "Stop"

function Out-Verdict([string]$Line, [int]$Code) {
    # one line, no control characters (names come from the system, but are printed as data)
    $clean = ($Line -replace '[\x00-\x1f\x7f]', ' ')
    if ($clean.Length -gt 300) { $clean = $clean.Substring(0, 300) }
    [Console]::Out.WriteLine($clean)
    exit $Code
}

function Get-SidName([string]$Sid) {
    try { return (New-Object Security.Principal.SecurityIdentifier $Sid).Translate([Security.Principal.NTAccount]).Value } catch { return "" }
}

function Get-AdsiMembers([string]$GroupName) {
    # each member as @{ Sid = "S-1-..." or ""; Class = "User" / "Group" / "" }
    $out = @()
    $g = [ADSI]"WinNT://./$GroupName,group"
    foreach ($m in @($g.psbase.Invoke("Members"))) {
        $sid = ""
        $cls = ""
        try {
            $b = $m.GetType().InvokeMember("objectSid", "GetProperty", $null, $m, $null)
            if ($b) { $sid = (New-Object Security.Principal.SecurityIdentifier($b, 0)).Value }
        } catch { $sid = "" }
        try { $cls = [string]$m.GetType().InvokeMember("Class", "GetProperty", $null, $m, $null) } catch { $cls = "" }
        $out += @{ Sid = $sid; Class = $cls }
    }
    return $out
}

function Get-CmdletMembers([string]$GroupSid) {
    $out = @()
    foreach ($m in @(Get-LocalGroupMember -SID $GroupSid -ErrorAction Stop -WarningAction SilentlyContinue)) {
        $sid = ""
        if ($m.SID) { $sid = [string]$m.SID.Value }
        $out += @{ Sid = $sid; Class = [string]$m.ObjectClass }
    }
    return $out
}

# a principal that is not a group and is never this local account: SYSTEM, LOCAL SERVICE,
# NETWORK SERVICE, service and virtual accounts
function Test-NotAGroup([string]$Sid) {
    if (@("S-1-5-18", "S-1-5-19", "S-1-5-20") -contains $Sid) { return $true }
    foreach ($p in "S-1-5-80-", "S-1-5-82-", "S-1-5-83-", "S-1-5-90-", "S-1-5-96-") {
        if ($Sid.StartsWith($p)) { return $true }
    }
    return $false
}

# the rights that make an account as strong as an administrator
$DangerRights = @("SeImpersonatePrivilege", "SeBackupPrivilege", "SeRestorePrivilege", "SeDebugPrivilege",
                  "SeTakeOwnershipPrivilege", "SeLoadDriverPrivilege", "SeManageVolumePrivilege",
                  "SeTcbPrivilege", "SeCreateTokenPrivilege", "SeAssignPrimaryTokenPrivilege",
                  "SeRelabelPrivilege")
# the groups a signed-in account carries (or a sign-in may add): Everyone, Authenticated Users,
# INTERACTIVE, BATCH, NETWORK, REMOTE INTERACTIVE LOGON, LOCAL, CONSOLE LOGON, Local account,
# This Organization, NTLM Authentication. Never SERVICE (S-1-5-6): only a service carries it
$CarriedSids = @("S-1-1-0", "S-1-5-11", "S-1-5-4", "S-1-5-3", "S-1-5-2", "S-1-5-14", "S-1-2-0",
                 "S-1-2-1", "S-1-5-113", "S-1-5-15", "S-1-5-64-10")

function Initialize-Lsa {
    # LsaEnumerateAccountRights through C# (Add-Type, once per process): the rights of one SID,
    # null with a reason when they cannot be read
    if ('FoundryAccountRights' -as [type]) { return }
    # no compiler warning (Windows PowerShell treats one as an error, and any text would make a
    # second line): the structs' fields are filled by the marshaller
    Add-Type -TypeDefinition @"
#pragma warning disable 169, 414, 649
using System;
using System.Runtime.InteropServices;
public static class FoundryAccountRights {
    [StructLayout(LayoutKind.Sequential)]
    private struct ObjectAttributes {
        public int Length; public IntPtr RootDirectory; public IntPtr ObjectName; public uint Attributes;
        public IntPtr SecurityDescriptor; public IntPtr SecurityQualityOfService;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct UnicodeString { public ushort Length; public ushort MaximumLength; public IntPtr Buffer; }
    [DllImport("advapi32.dll")]
    private static extern uint LsaOpenPolicy(IntPtr system, ref ObjectAttributes attributes, uint access, out IntPtr policy);
    [DllImport("advapi32.dll")]
    private static extern uint LsaEnumerateAccountRights(IntPtr policy, byte[] sid, out IntPtr rights, out uint count);
    [DllImport("advapi32.dll")]
    private static extern uint LsaFreeMemory(IntPtr buffer);
    [DllImport("advapi32.dll")]
    private static extern uint LsaClose(IntPtr policy);
    [DllImport("advapi32.dll")]
    private static extern uint LsaNtStatusToWinError(uint status);
    public static string[] Rights(string sid, ref string error) {
        System.Security.Principal.SecurityIdentifier s = new System.Security.Principal.SecurityIdentifier(sid);
        byte[] b = new byte[s.BinaryLength];
        s.GetBinaryForm(b, 0);
        ObjectAttributes oa = new ObjectAttributes();
        oa.Length = Marshal.SizeOf(typeof(ObjectAttributes));
        IntPtr policy;
        // POLICY_LOOKUP_NAMES
        uint st = LsaOpenPolicy(IntPtr.Zero, ref oa, 0x00000800, out policy);
        if (st != 0) { error = "LsaOpenPolicy: Windows error " + LsaNtStatusToWinError(st); return null; }
        try {
            IntPtr p;
            uint n;
            st = LsaEnumerateAccountRights(policy, b, out p, out n);
            // STATUS_OBJECT_NAME_NOT_FOUND: the SID holds no right
            if (st == 0xC0000034) { return new string[0]; }
            if (st != 0) { error = "LsaEnumerateAccountRights: Windows error " + LsaNtStatusToWinError(st); return null; }
            try {
                string[] list = new string[n];
                int size = Marshal.SizeOf(typeof(UnicodeString));
                for (int i = 0; i < n; i++) {
                    UnicodeString u = (UnicodeString)Marshal.PtrToStructure(new IntPtr(p.ToInt64() + (long)i * size), typeof(UnicodeString));
                    list[i] = Marshal.PtrToStringUni(u.Buffer, u.Length / 2);
                }
                return list;
            } finally { LsaFreeMemory(p); }
        } finally { LsaClose(policy); }
    }
}
"@
}

function Get-LocalGroupList {
    # every local group of this PC as @{ Sid; Name }: ADSI, else Get-LocalGroup
    $out = @()
    try {
        $pc = [ADSI]"WinNT://."
        $children = $pc.psbase.Children
        [void]$children.SchemaFilter.Add("group")
        foreach ($g in $children) {
            if ([string]$g.psbase.SchemaClassName -ne "group") { continue }
            $b = $g.psbase.Properties["objectSid"].Value
            if (-not $b) { throw "a local group without a SID" }
            $out += @{ Sid = (New-Object Security.Principal.SecurityIdentifier($b, 0)).Value; Name = [string]$g.psbase.Name }
        }
        if ($out.Count -eq 0) { throw "no local group read" }
        return $out
    } catch {
        $out = @()
        foreach ($g in @(Get-LocalGroup -ErrorAction Stop)) { $out += @{ Sid = [string]$g.SID.Value; Name = [string]$g.Name } }
        return $out
    }
}

function Get-RightsVerdict([string]$Sid) {
    # "" when the account holds none of $DangerRights; "admin: right <name>[ through <group>]";
    # "unknown: <reason>" when a group or the rights could not be read
    $base = @{}
    $base[$Sid] = $true
    foreach ($s in $CarriedSids) { $base[$s] = $true }
    $check = New-Object System.Collections.Generic.List[string]
    $check.Add($Sid)
    foreach ($s in $CarriedSids) { $check.Add($s) }
    $groups = $null
    try { $groups = @(Get-LocalGroupList) } catch { return "unknown: the local groups could not be read" }
    # a local group holds the account, or a group it carries (local groups hold no local group)
    foreach ($g in $groups) {
        $members = $null
        try { $members = @(Get-AdsiMembers $g.Name) } catch {
            try { $members = @(Get-CmdletMembers $g.Sid) } catch { $members = $null }
        }
        if ($null -eq $members) { return "unknown: the members of $($g.Name) could not be read" }
        foreach ($m in $members) {
            if ($m.Sid -and $base.ContainsKey([string]$m.Sid)) { if (-not $check.Contains($g.Sid)) { $check.Add($g.Sid) }; break }
        }
    }
    try { Initialize-Lsa } catch { return "unknown: the account rights could not be read (" + $_.Exception.Message + ")" }
    foreach ($s in $check) {
        $why = ""
        $rights = [FoundryAccountRights]::Rights($s, [ref]$why)
        $who = Get-SidName $s
        if (-not $who) { $who = $s }
        if ($null -eq $rights) { return "unknown: the rights of $who could not be read ($why)" }
        foreach ($r in $rights) {
            if ($DangerRights -contains [string]$r) {
                if ($s -eq $Sid) { return "admin: right $r" }
                return "admin: right $r through $who"
            }
        }
    }
    return ""
}

function Invoke-AccountCheck {
    try {
        if ($User -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$') { Out-Verdict "unknown: '$User' is not a local account name" 4 }

        # the account: local (this PC's own accounts), enabled; its SID
        $sid = ""
        $enabled = $null
        try {
            $u = Get-LocalUser -Name $User -ErrorAction Stop
            $sid = [string]$u.SID.Value
            $enabled = [bool]$u.Enabled
        } catch {
            try {
                $a = [ADSI]"WinNT://./$User,user"
                $b = $a.psbase.Properties["objectSid"].Value
                if ($b) { $sid = (New-Object Security.Principal.SecurityIdentifier($b, 0)).Value }
                $flags = [int]$a.psbase.Properties["userFlags"].Value
                $enabled = -not ($flags -band 2)          # ADS_UF_ACCOUNTDISABLE
            } catch { $sid = "" }
        }
        if (-not $sid) { Out-Verdict "unknown: there is no local account '$User'" 4 }
        # a local account's SID is this PC's account domain plus its RID
        $machine = ""
        try {
            $admin500 = @(Get-LocalUser -ErrorAction Stop | Where-Object { $_.SID.Value -match '-500$' } | Select-Object -First 1)
            if ($admin500.Count -gt 0) { $machine = $admin500[0].SID.AccountDomainSid.Value }
        } catch { $machine = "" }
        if (-not $machine) {
            try { $machine = (New-Object Security.Principal.SecurityIdentifier $sid).AccountDomainSid.Value } catch { $machine = "" }
        }
        if (-not $sid.StartsWith("S-1-5-21-") -or -not $machine -or -not $sid.StartsWith($machine + "-")) {
            Out-Verdict "unknown: '$User' is not a local account of this PC" 4
        }
        if ($null -eq $enabled) { Out-Verdict "unknown: could not read whether '$User' is enabled" 4 }
        if (-not $enabled) { Out-Verdict "unknown: disabled" 4 }

        $groups = @("S-1-5-32-544", "S-1-5-32-547", "S-1-5-32-548", "S-1-5-32-549", "S-1-5-32-550", "S-1-5-32-551",
                    "S-1-5-32-578", "S-1-5-32-582")
        $doubt = ""
        foreach ($gsid in $groups) {
            $gfull = Get-SidName $gsid
            if (-not $gfull) {
                # this PC has no such group (the operators groups live on domain controllers);
                # Administrators always exists: not reading it is a doubt
                if ($gsid -eq "S-1-5-32-544") { Out-Verdict "unknown: the Administrators group (S-1-5-32-544) could not be read" 4 }
                continue
            }
            $gname = $gfull.Split("\")[-1]
            $members = $null
            try { $members = @(Get-AdsiMembers $gname) } catch {
                try { $members = @(Get-CmdletMembers $gsid) } catch { $members = $null }
            }
            if ($null -eq $members) { Out-Verdict "unknown: the members of $gname could not be read" 4 }
            foreach ($m in $members) {
                $msid = [string]$m.Sid
                if ($msid -and $msid -eq $sid) { Out-Verdict "admin: $gname" 3 }
                if ($doubt) { continue }
                if (-not $msid) { $doubt = "$gname holds a member that cannot be resolved"; continue }
                $mname = Get-SidName $msid
                if (-not $mname) { $doubt = "$gname holds $msid (cannot be resolved)"; continue }
                if (Test-NotAGroup $msid) { continue }
                if ($msid.StartsWith("S-1-5-21-") -and ([string]$m.Class) -match '^User$') { continue }
                # a group (local, well-known or a domain's), or a class that was not read
                $doubt = "$gname holds $mname"
            }
        }
        # the rights: one held (by the account or a group it carries) is admin, whatever doubt
        # the groups left; a read that failed is unknown
        $rv = Get-RightsVerdict $sid
        if ($rv -like "admin: *") { Out-Verdict $rv 3 }
        if ($doubt) { Out-Verdict "unknown: $doubt" 4 }
        if ($rv) { Out-Verdict $rv 4 }
        Out-Verdict "standard" 0
    } catch {
        Out-Verdict ("unknown: the check failed (" + $_.Exception.Message + ")") 4
    }
}

Invoke-AccountCheck
'@

# the router calls (enroll, repair, ready, health) in Python, as the Linux installers make
# them: an https router is pinned to -Fingerprint (PowerShell 5.1 cannot pin a self-signed
# certificate); without one its certificate must pass the normal check, or is asked about. Values
# never printed.
$Helper = @'
import hashlib, http.client, json, os, re, socket, ssl, sys, urllib.parse
def conn(router, fp, ask=True):
    # (connection, the certificate to pin or "", trusted by the normal check)
    u = urllib.parse.urlsplit(router)
    if u.scheme != "https":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30), "", False
    bad = ""
    if not fp:
        # no fingerprint: this machine's normal check (chain, name, dates). Passed: go on, nothing
        # is asked and nothing pinned. Only a certificate that fails it is shown and asked about
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30,
                                        context=ssl.create_default_context())
        try:
            c.connect()
            return c, "", True
        except ssl.SSLCertVerificationError as e:
            c.close()
            bad = e.verify_message or str(e)
            if os.environ.get("NO_PIN") == "1":     # -Fingerprint none: this check alone decides
                sys.exit("X the router's certificate is not trusted here (" + bad + "): stopped, nothing sent. "
                         "With -Fingerprint none only a trusted certificate counts: is the address your "
                         "DNS name, and its certificate in date")
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
    c.connect()
    got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper()
    got = ":".join(got[i:i + 2] for i in range(0, len(got), 2))
    if fp and fp.replace(":", "").upper() != got.replace(":", ""):
        sys.exit(f"X the router's certificate is {got}, not the one expected: stopped. (For your DNS "
                 "name with a trusted certificate: -Fingerprint none forgets the stored one)")
    if not fp and not ask:
        sys.exit(f"the router's certificate is not trusted here ({bad})")
    if not fp and os.environ.get("UNATTENDED") == "1":
        # v0.181.355 (slot upgrade): nothing is asked in an unattended run (exit 11: the
        # installer stops, saying the certificate needs an answer)
        sys.stderr.write(f"X the router's certificate (SHA-256 {got}) needs an answer: this PC does "
                         f"not trust it by itself ({bad})\n")
        sys.exit(11)
    if not fp:
        # v0.181.354 (D62, A-L3): on the console (stderr), never on stdout, which the installer
        # captures: the question and the fingerprint are seen before an answer is read
        sys.stderr.write(f"   router certificate SHA-256: {got}\n"
                         f"   This PC does not trust it by itself ({bad}).\n"
                         "   If you gave your DNS name, stop: a trusted certificate asks nothing,\n"
                         "   so something is wrong there.\n"
                         "   Same as Access -> Secrets -> Transport shows? [y/N] ")
        sys.stderr.flush()
        if sys.stdin.readline().strip().lower() != "y":
            sys.exit("X stopped: certificate not confirmed")
    return c, got, False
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
def http_said(status):
    # nothing here follows a redirect
    return (f"HTTP {status}, a redirect and not the router's own answer. Does your reverse proxy ask for "
            "its own sign-in? It must leave out the paths that machines use (docs/INSTALL_ROUTER.md, "
            "section 6)" if 300 <= status < 400 else f"HTTP {status}")
def why(st, d):
    e = d.get("error") or {}
    return (e.get("message") if isinstance(e, dict) else str(e)) or http_said(st)
cmd = sys.argv[1]
router, fp, out = os.environ.get("ROUTER", ""), os.environ.get("FINGERPRINT", ""), os.environ.get("OUT", "")
if cmd == "health":
    try:
        # v0.181.355 (fix round 2): an unattended run with no fingerprint meets the certificate
        # question here (exit 11, named by the installer), not "no release"
        c, _, _ = conn(router, fp, ask=os.environ.get("UNATTENDED") == "1")
        st, d = call(c, "GET", "/health")
        print(d.get("version") or "")
    except SystemExit as e:
        # v0.181.355 (fix round 2): the certificate question in an unattended run stays exit 11
        # (the installer names it); any other stop reads as no release, as before
        if e.code == 11:
            raise
        print("")
    except OSError:
        print("")
elif cmd == "release":
    # v0.181.365 (R2b): the router's release before a code is used, whatever certificate it shows
    # (as the shell installers read it; the certificate is confirmed at the enrolment). It only says
    # which release's signature is checked first; nothing is sent
    try:
        u = urllib.parse.urlsplit(router)
        if u.scheme == "https":
            ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
            c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
        else:
            c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30)
        c.request("GET", "/health"); d = json.loads(c.getresponse().read(1 << 20) or b"{}")
        print(d.get("version") or "")
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        print("")
elif cmd in ("enroll", "repair"):
    try:
        c, pinned, trusted = conn(router, fp)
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
    # v0.181.379: always over what the router sent; tls_trusted = the normal check passed
    d["router"], d["tls_pinned"], d["tls_trusted"] = router, pinned, trusted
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
elif cmd == "lanes-key":
    # v0.181.351 (item 2): the lanes account's own key (secrets scope, pulls only), asked for
    # with the slot key; the answer's key is written to sys.argv[2] (a file in this run's private
    # folder) only when it looks like a client key. Never printed
    key = open(os.environ["KEYFILE"], encoding="utf-8").read().strip()
    try:
        c, _, _ = conn(router, fp, ask=False)
        st, d = call(c, "POST", "/v1/foundry/secrets/lanes-key", body={}, key=key)
    except OSError as e:
        sys.exit(f"cannot reach the router ({e})")
    key = None
    if st != 200:
        sys.exit("the router gave no lanes key: " + why(st, d))
    lk = d.get("key") if isinstance(d, dict) else None
    if not isinstance(lk, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", lk):
        sys.exit("the router's lanes key is not a client key: nothing written")
    fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(lk)
    lk = None
elif cmd == "ready":
    key = open(os.environ["KEYFILE"], encoding="utf-8").read().strip()
    try:
        c, _, _ = conn(router, fp, ask=False)
        st, d = call(c, "POST", "/v1/foundry/secrets/ready",
                     body={"studio_gate": os.environ.get("STUDIO_GATE") == "1",
                           # v0.181.347 (D60): the non-admin account the lanes run as
                           "lanes_user": os.environ.get("LANES_USER", "")}, key=key)
    except OSError as e:
        sys.exit(f"cannot reach the router ({e})")
    if st != 200:
        # v0.181.351 (C-1): a lanes account other than the stored one: an admin changes it on
        # Access -> Machines first (exit 9: the installer stops)
        e = d.get("error") if isinstance(d, dict) else None
        if st == 409 and isinstance(e, dict) and e.get("code") == "lanes_user_locked":
            print(why(st, d), file=sys.stderr)
            sys.exit(9)
        sys.exit(why(st, d))
    if d.get("note"):
        print(f"   !!  {d['note']}")
    # v0.181.351 (C-3): a slot an admin switched off stays off through installer runs
    if d.get("enabled") is False:
        print("   !!  the router keeps this slot switched off"
              + (f" (switched off by {d['switched_off_by']})" if d.get("switched_off_by") else ""))
        sys.exit(10)
'@

# v0.181.363 (phase 8 R5b): install\release-fetch.py, the same text in every installer (a test
# keeps them equal): Foundry at the router's release from its release sources, checked
$ReleaseFetch = @'
# ---- release fetch (phase 8 R5b): the same text in every installer (install/release-fetch.py)
"""Foundry at one release from the router's release sources, read and checked, in a bare
repository the installer then clones from. Standard library and git only.

    python release-fetch.py <release> <new folder> <trusted: yes|no>   (the list on stdin)

The list is the `release_sources` of an enrolment or repair answer, or GET
/v1/foundry/release-source. Trusted = read over https with the router's certificate pinned, or
trusted here; else only GitHub's default repository in it counts. Exit codes:
  0   the folder holds refs/tags/v<release> and refs/heads/main
  10  nothing to do: GitHub's default repository only and no release key (nothing was requested)
  12  stopped: no source, or no signature, could be read now. Try again later
  1   stopped: another certificate, different commits, a signature that does not fit
Environment: RELEASE_SIGNERS and SIGS_FROM (the installer's own constants), SSH_KEYGEN (its path
on Windows), FOUNDRY_ALLOW_UNVERIFIED=1 (GitHub only; never opens the LAN copy).
The read-only account's token goes to git through the environment and to the LAN server in a
header: never into an argument, a file or a message."""
import base64, hashlib, http.client, json, os, re, shutil, ssl, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request

REPO, CAP = "Vipast82/foundry-router", 1 << 20
GITHUB = "https://github.com"
REPO_RE = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}"
HOST_RE = r"https://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)(:\d{1,5})?"


class Away(Exception):
    """No usable answer from this source: the next one is tried."""


def stop(text, code=1):
    sys.stderr.write("\n\u2717 " + text + ": stopped, nothing changed\n")
    sys.exit(code)


def line(text, n=300):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", str(text or "")).strip()[:n]


def note(text):
    print("   ! " + text, flush=True)


def ver(v):
    return tuple(int(x) for x in v.split("."))


class Source:
    def __init__(self, repo, host="", cert="", user="", token=""):
        self.repo, self.host, self.cert, self.user, self.token = repo, host, cert, user, token
        self.id = "local" if host else "github"
        self.name = f"the LAN copy ({host})" if host else "GitHub"
        self.web = f"{host or GITHUB}/{repo}"
        self.auth = "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode() \
            if user and token else ""

    def clean(self, text):
        t = str(text or "")
        if self.auth:
            t = t.replace(self.auth[6:], "[secret]").replace(self.token, "[secret]")
        return line(t)

    def connect(self):
        """A connection to the LAN server: its certificate is the pinned one, or the run stops."""
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        u = urllib.parse.urlsplit(self.host)
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=20, context=ctx)
        try:
            c.connect()
        except (OSError, http.client.HTTPException) as e:
            raise Away(line(e) or type(e).__name__)
        der = c.sock.getpeercert(binary_form=True) or b""
        got = hashlib.sha256(der).hexdigest()
        if got != self.cert:
            c.close()
            stop(f"{self.name} showed a certificate (SHA-256 {got}) that is not the pinned one "
                 f"({self.cert})")
        return c, der

    def read(self, url):
        """The body of one of this source's own files (404 = Away)."""
        end = time.monotonic() + 60
        try:
            if not self.host:
                with urllib.request.urlopen(url, timeout=20) as r:
                    return drain(r, end)
            for _ in range(5):
                c, _der = self.connect()
                try:
                    c.request("GET", url[len(self.host):], headers={
                        "User-Agent": "foundry-installer",
                        **({"Authorization": self.auth} if self.auth else {})})
                    r = c.getresponse()
                    loc = r.getheader("Location")
                    if r.status == 200:
                        return drain(r, end)
                    if r.status in (401, 403):
                        raise Away("it asks for a sign-in")
                    if r.status not in (301, 302, 303, 307, 308) or not loc:
                        raise Away(f"HTTP {r.status}")
                    url = urllib.parse.urljoin(url, loc)
                    if url.split("?")[0].rstrip("/").endswith("/user/login"):
                        raise Away("it asks for a sign-in")     # its page is no SHA256SUMS
                finally:
                    c.close()
                if not url.startswith(self.host + "/"):
                    raise Away("a redirect to another server")
            raise Away("too many redirects")
        except urllib.error.HTTPError as e:
            raise Away(f"HTTP {e.code}")
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise Away(self.clean(e) or type(e).__name__)


def drain(r, end):
    buf = b""
    while True:
        if time.monotonic() > end:
            raise Away("no answer within the time allowed")
        part = r.read1(65536)
        if not part:
            if getattr(r, "length", None):
                raise Away("the answer was cut off")
            return buf
        buf += part
        if len(buf) > CAP:
            raise Away("the answer is too large")


def sources(doc, trusted):
    """The list's usable entries, in its order (GitHub's default repository when none is)."""
    rows = doc.get("sources") if isinstance(doc, dict) else None
    out = []
    for e in rows if isinstance(rows, list) else []:
        e = e if isinstance(e, dict) else {}
        repo, cert, url = (str(e.get(k) or "") for k in ("repo", "cert_sha256", "git_url"))
        if not re.fullmatch(REPO_RE, repo) or ".." in repo or repo.endswith((".git", "/.")):
            continue
        if e.get("id") == "github" and (repo == REPO or trusted):
            src = Source(repo)
        elif e.get("id") == "local":
            host = url[:-len(repo) - 5] if url.endswith(f"/{repo}.git") else ""
            if not re.fullmatch(HOST_RE, host) or not re.fullmatch(r"[0-9a-fA-F]{64}", cert):
                note("the LAN copy in the router's list has no usable address or certificate")
                continue
            if not trusted:
                note("the router names a LAN copy, but its answer did not come over https with its "
                     "certificate pinned or trusted: only GitHub is used (give the router's https "
                     "address)")
                continue
            user, token = str(e.get("read_user") or ""), str(e.get("read_token") or "")
            if not (re.fullmatch(r"[A-Za-z0-9._-]{1,40}", user)
                    and re.fullmatch(r"[A-Za-z0-9]{20,128}", token)):
                user = token = ""
            src = Source(repo, host, cert.lower(), user, token)
        else:
            continue
        if all(src.id != s.id for s in out):
            out.append(src)
    return out or [Source(REPO)]


def git(dest, *args, env=None, timeout=900):
    """(exit code, output) of one git command in the folder."""
    full = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("GIT_SSL_", "GIT_TRACE", "GIT_CURL_", "GIT_CONFIG", "GIT_DIR", "GIT_WORK_TREE",
         "GIT_INDEX_FILE", "GIT_OBJECT", "GIT_ALTERNATE"))}
    full.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "GCM_INTERACTIVE": "never",
                 "LC_ALL": "C", "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
                 "GIT_HTTP_LOW_SPEED_TIME": "60", **(env or {})})
    # its output goes to a file: after a timeout a child of git may hold a pipe open for good
    with tempfile.TemporaryFile() as out:
        try:
            # --git-dir: -C would be refused where safe.bareRepository is explicit
            p = subprocess.run(["git", "--git-dir", dest, *args], env=full, timeout=timeout,
                               stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        except subprocess.TimeoutExpired:
            return 124, "git did not finish in time"
        except OSError as e:
            stop(f"git cannot be started ({line(e)})")
        out.seek(0)
        return p.returncode, out.read(CAP).decode("utf-8", "replace")


def lan_env(src, tmp):
    """git's settings for the LAN copy: the pinned certificate is its only authority. Bound to
    the repository's own address, so this machine's git settings cannot weaken them."""
    c, der = src.connect()
    c.close()
    ca, none = os.path.join(tmp, "ca.pem"), os.path.join(tmp, "none")
    os.makedirs(none, exist_ok=True)
    with open(ca, "w", encoding="ascii", newline="\n") as f:
        f.write(ssl.DER_cert_to_PEM_cert(der))
    at = f"http.{src.web}.git."
    kv = [("credential.helper", ""), (at + "sslCAInfo", ca.replace("\\", "/")),
          (at + "sslCAPath", none.replace("\\", "/")), (at + "sslVerify", "true"),
          (at + "followRedirects", "false"), (at + "proxy", ""), (at + "extraHeader", "")]
    if src.auth:
        kv.append((at + "extraHeader", "Authorization: " + src.auth))
    if os.name == "nt":
        kv.append((at + "sslBackend", "openssl"))           # schannel ignores sslCAInfo
    env = {"GIT_CONFIG_COUNT": str(len(kv))}
    for i, (k, v) in enumerate(kv):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def fetch(src, dest, tag, tmp):
    """The commit and the tag object of `tag` at this source, read into its own refs."""
    env = None
    if src.host:
        m = re.search(r"version (\d+)\.(\d+)", git(dest, "version")[1])
        if not m or (int(m[1]), int(m[2])) < (2, 31):
            raise Away("this machine's git is older than 2.31, which the LAN copy needs")
        env = lan_env(src, tmp)
    ns = f"refs/foundry/src/{src.id}"
    code, out = git(dest, "fetch", "--quiet", "--no-tags", src.web + ".git",
                    f"+refs/tags/{tag}:{ns}/tag", f"+refs/heads/main:{ns}/main", env=env)
    if code:
        if src.host:
            # only what can mean another certificate (not "has expired": that is the pinned one)
            if re.search(r"self[- ]signed certificate|unable to get (?:local )?issuer|"
                         r"unable to verify the first certificate", out, re.I):
                stop(f"git was shown another certificate by {src.name} than the pinned one")
            src.connect()[0].close()                        # changed meanwhile: this stops
        raise Away(f"it has no tag {tag}" if "find remote ref refs/tags/" in out
                   else src.clean(out) or f"git fetch exit {code}")
    got = []
    for ref in (f"{ns}/tag^{{commit}}", f"{ns}/tag"):
        code, oid = git(dest, "rev-parse", "--verify", "--quiet", ref)
        if code or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid.strip()):
            stop(f"the tag {tag} of {src.name} is not a commit")
        got.append(oid.strip())
    if git(dest, "merge-base", "--is-ancestor", got[0], f"{ns}/main")[0]:
        stop(f"{tag} is not on main of {src.name}")
    return got


def signed(src, release, commit, signers, tmp):
    """The release key's signature over this source's SHA256SUMS names the release, the file and
    the commit."""
    files = []
    for name in ("SHA256SUMS", "SHA256SUMS.sig"):
        files.append(src.read(f"{src.web}/releases/download/v{release}/{name}"))
    allowed, sig = os.path.join(tmp, "allowed"), os.path.join(tmp, "sig")
    with open(allowed, "w", encoding="ascii", newline="\n") as f:
        for key in signers:
            f.write(f'foundry-release namespaces="foundry-release" {key}\n')
    with open(sig, "wb") as f:
        f.write(files[1])
    # on Windows never from PATH: the installer names the one it found
    keygen = os.environ.get("SSH_KEYGEN") or ("" if os.name == "nt" else "ssh-keygen")
    try:
        if not keygen:
            raise OSError("no ssh-keygen")
        p = subprocess.run([keygen, "-Y", "verify", "-f", allowed, "-I", "foundry-release",
                            "-n", "foundry-release", "-s", sig], input=files[0], timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if p.returncode and re.search(rb"(unknown|illegal|invalid) option", p.stderr):
            raise OSError("too old for -Y verify")
    except (OSError, subprocess.TimeoutExpired):
        why = "no ssh-keygen with -Y verify here"
        if os.environ.get("FOUNDRY_ALLOW_UNVERIFIED") == "1":
            raise Away(why) from None                # as an unread one: GitHub goes on, loudly
        stop(f"cannot check v{release}'s signature: {why}")
    if p.returncode:
        stop(f"v{release}'s SHA256SUMS from {src.name} is not signed by the release key")
    at = {}
    for ln in files[0].decode("utf-8", "replace").splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[0][0] == "@":
            at.setdefault(parts[0], []).append(parts[1])
    if at.get("@release") != [release] or at.get("@file") != ["SHA256SUMS"]:
        stop(f"v{release}'s SHA256SUMS from {src.name} is signed for another release or file")
    if at.get("@commit") != [commit]:
        stop(f"v{release}'s signed SHA256SUMS from {src.name} names another commit than its tag "
             f"({commit})")


def main():
    release, dest, trusted = sys.argv[1], sys.argv[2], sys.argv[3] == "yes"
    if not re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", release):
        stop("the release is not a release number (n.n.n)")
    signers = [k.strip() for k in os.environ.get("RELEASE_SIGNERS", "").splitlines() if k.strip()]
    since = os.environ.get("SIGS_FROM", "").strip()
    allow = os.environ.get("FOUNDRY_ALLOW_UNVERIFIED") == "1"
    try:
        doc = json.loads(sys.stdin.buffer.read(CAP) or b"{}")
    except (ValueError, RecursionError):
        doc = {}
    srcs = sources(doc, trusted)
    if len(srcs) == 1 and not srcs[0].host and srcs[0].repo == REPO and not signers:
        sys.exit(10)
    old = bool(signers and since and ver(release) < ver(since))
    if old and not allow:
        stop(f"v{release} is older than v{since}, the first signed release. Use a router at "
             f"v{since} or later, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
    tag, tmp = f"v{release}", tempfile.mkdtemp(prefix="foundry-rel-")
    try:
        os.mkdir(dest, 0o755)
        if git(dest, "init", "--quiet", "--bare")[0]:
            stop("git could not make a folder for the release")
        got = []
        for src in srcs:
            try:
                got.append((src, *fetch(src, dest, tag, tmp)))
            except Away as e:
                note(f"{src.name} did not give {tag}: {e}")
        if not got:
            stop(f"cannot download Foundry {tag} from any source", 12)
        if len({g[1] for g in got}) > 1:
            stop(f"the release sources name different commits for {tag}: "
                 + ", ".join(f"{g[0].name} {g[1]}" for g in got))
        commit, why, checked = got[0][1], [], False
        for src, *_ in got if signers and not old else []:
            try:
                signed(src, release, commit, signers, tmp)
                checked = True
                break
            except Away as e:
                why.append(f"{src.name}: {e}")
        if not checked:
            if all(g[0].host for g in got):
                stop(f"only {got[0][0].name} answered, and it counts alone only with a signature "
                     "by the release key" + (f" ({'; '.join(why)})" if why else
                     f". v{release} is older than the first signed release" if old else
                     ", which this installer does not know yet"), 12)
            if why and not allow:
                stop(f"the signed SHA256SUMS of {tag} could not be read ({'; '.join(why)})", 12)
            if why or old:
                note(f"!!! {tag} is NOT VERIFIED by a signature ({'; '.join(why) or 'too old'}): "
                     "FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway")
        # only what was compared: main is the tag's commit, and the tag object is GitHub's (it
        # holds a name of its own) or none. The LAN server's own main never leaves this folder
        obj = next((g[2] for g in got if not g[0].host), commit)
        for args in (("update-ref", f"refs/tags/{tag}", obj),
                     ("update-ref", "refs/heads/main", commit),
                     ("symbolic-ref", "HEAD", "refs/heads/main")):
            if git(dest, *args)[0]:
                stop("git could not write the release's refs")
        for src in srcs:
            for name in ("tag", "main"):
                git(dest, "update-ref", "-d", f"refs/foundry/src/{src.id}/{name}")
        print(f"   \u2713 Foundry {tag} read from " + " and ".join(g[0].name for g in got)
              + (", signed by the release key" if checked else "")
              + (": the same commit" if len(got) > 1 else ""), flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")
main()
# ---- end release fetch
'@

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
         ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Die "run this as an administrator (it installs the OpenSSH server)" }
# v0.181.355 (slot upgrade): an unattended run only repairs with this slot's enrolment (a run
# that enrols asks for its code)
if ($Unattended -and -not $Repair) { Die "-Unattended is only for -Repair (a run without it may ask for a code): run install\slot.ps1 -Repair -Unattended" }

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
$slotKeyReaders = @()      # v0.181.351: accounts an earlier release let read the slot key (step 5)
# v0.181.343 (D49 W1): the coordinator reaches a Windows slot at C:\Foundry (slots.py
# WINDOWS_HOST_ROOT, its slot.env and slot-proc); another root would leave it guarding the
# wrong project and every busy check saying busy
if ($Root.Replace('/', '\').TrimEnd('\') -ne "C:\Foundry") {
    Die "-Root: a Windows slot lives in C:\Foundry (the coordinator looks for it there); another folder is not supported yet"
}
$slotDir = Join-Path $Root "studio-slot"
$keyFile = Join-Path $slotDir "slot-key.txt"
$lanesKeyFile = Join-Path $slotDir "lanes-key.txt"     # v0.181.351: the lanes account's own key (it only pulls)
$slotJson = Join-Path $slotDir "slot.json"           # router, fingerprint, slot (no secret)
$cfgDir = Join-Path $env:APPDATA "FoundryClient"
$enrolled = (Test-Path $keyFile) -and -not $Reenrol
# v0.181.354 (D62, gap 5): slot.json is read only after C:\Foundry's early lock and owner check
# (below: any account could have written it into a C:\Foundry made before a run of this
# installer went to the end); here only whether it is there. Without it, the router and the
# lanes account come from this run's options (or this account's client.toml, or a question)
$meId = [Security.Principal.WindowsIdentity]::GetCurrent()
$meSid = $meId.User.Value
$slotJsonFound = Test-Path -LiteralPath $slotJson
if (-not $Router -and -not $slotJsonFound) { $Router = Get-RouterFromClient }
if (-not $LanesUser -and -not $slotJsonFound) { Die "-LanesUser <account>: the non-admin Windows account the lanes and the gate's pipeline run as is required (D60). Make a standard account, sign in to it once, then run this again with -LanesUser <it>" }
# v0.181.347 (D60): the lanes account, required (a re-run takes the one named before); one
# named here is checked before anything changes (one from slot.json once it is read)
$lanesAcct = $null
if ($LanesUser) {
    $lanesAcct = Get-StudioAccount $LanesUser "-LanesUser"
    if ($studio -and $studio.Sid -eq $lanesAcct.Sid) { Die "-LanesUser: '$LanesUser' is the Studio account; the lanes run in a third account (D60)" }
}
$prevLanes = ""
$oldLanesSid = ""
$prevStudio = ""
$oldStudioSid = ""
$script:SlotLock = $null       # v0.181.354 (D62, A-L1): the slot lock while this run holds it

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
    $env:NO_PIN = $(if ($noPin) { "1" } else { "" })
    # v0.181.355 (slot upgrade): the certificate question stops an unattended run (exit 11)
    $env:UNATTENDED = $(if ($Unattended) { "1" } else { "" })
    $out = & py -3.12 $api @HelperArgs
    $code = $LASTEXITCODE
    Remove-Item Env:ROUTER, Env:FINGERPRINT, Env:OUT, Env:NO_PIN, Env:UNATTENDED -ErrorAction SilentlyContinue
    $global:LASTEXITCODE = $code
    return $out
}

# v0.181.379: Windows fetches a public root certificate the first time one of its own programs meets
# it, and Python sees only the roots that are there. So one request of Windows's own to the router
# before its certificate is checked the normal way (no -Fingerprint). Its answer is not used
function Update-RootCertificates {
    if ($Fingerprint -or $Router -notlike "https://*") { return }
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -MaximumRedirection 0 "$Router/health" | Out-Null } catch { }
}

try {
    # ------------------------------------------------------------------- C:\Foundry, locked first
    # v0.181.349: C:\Foundry is locked as soon as it is made or found, before the enrolment
    # writes in it and before the spec check (2b) runs anything. Until step 5 it inherited C:\'s
    # Authenticated Users: Modify, so a run stopped on the way (2b stops a new slot below the
    # minimum) left it writable by every account. The same commands as step 5's for the root
    # (step 5 applies them again and adds the lanes and Studio grants below it)
    # The order: the root's DACL (no other account writes in it from here), then the owners
    # (root always; every item without the mark), then the link checks, then /setowner.
    # v0.181.354 (D62, A-L6): the owner check (read only) before the link checks, which take back
    # a folder that shuts administrators out (so the check still names who made it); and before
    # slot.json is read and the router is asked for its release (gap 5)
    $rootFound = Test-Path -LiteralPath $Root
    if ($rootFound -and ([IO.File]::GetAttributes($Root) -band [IO.FileAttributes]::ReparsePoint)) {
        Die "$Root is a link (junction or symbolic link): remove it, then run this again"
    }
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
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
                 "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464", $meSid)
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
            if ($PSBoundParameters.ContainsKey("LanesUser") -and $lanesAcct) {
                foreach ($d in (Join-Path $Root "lanes"), (Join-Path $Root "secrets"),
                               (Join-Path $slotDir "work"), (Join-Path $slotDir "state"),
                               (Join-Path $slotDir "rokit")) { $alsoIn[$d] = @($lanesAcct.Sid) }
            }
            if ($studio) { $alsoIn[(Join-Path $slotDir "relay")] = @($studio.Sid) }
            $foreign = @(Get-ForeignOwned $Root $trusted $alsoIn)
            if ($foreign.Count -gt 0) {
                Die "$Root holds items another account made before a run of this installer went to the end here: $($foreign -join '; '). Check them, remove $Root (or move it aside) and run this again (removing it removes the slot's enrolment too: then use a new code). Items of the lanes and Studio accounts in their own folders pass when -LanesUser and -StudioUser name them"
            }
        }
    }
    # the link checks (a folder there that shuts administrators out is taken back first): after
    # the owner check (A-L6), before any recursive icacls
    foreach ($d in (Join-Path $Root "lanes"), (Join-Path $Root "secrets"),
                   (Join-Path $slotDir "work"), (Join-Path $slotDir "state"),
                   (Join-Path $slotDir "rokit")) { Assert-NoReparse $d }
    # v0.181.351 (review): the relay folder too (the Studio account writes below it), before the
    # recursive /setowner below walks it
    Assert-NoReparse (Join-Path $slotDir "relay") "the Studio account"
    if (-not $lastComplete) {
        & icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null
        Test-Exit "icacls $Root /setowner"
    } else {
        # a run went to the end: step 5 makes everything administrators' again (/T); here only
        # the root, so the tree is not walked twice
        & icacls $Root /setowner "*S-1-5-32-544" /L /C /Q | Out-Null
        Test-Exit "icacls $Root /setowner"
    }
    Ok "$Root locked (administrators and SYSTEM write, other accounts read)"

    # ------------------------------------------------------------------------ slot.json (gap 5)
    # v0.181.354 (D62): what an earlier run kept (no secret), read now that only administrators
    # write in C:\Foundry and its owners were checked; every value taken from it is checked
    # first (Read-SlotJson). An option of this run wins over it
    $known = Read-SlotJson $slotJson
    if (-not $Router -and $known.router) { $Router = $known.router }
    if (-not $Router) { $Router = Get-RouterFromClient }
    $noPin = $Fingerprint -eq "none"      # v0.181.379: the stored one is forgotten, and nothing is asked
    if ($noPin) { $Fingerprint = "" }
    elseif (-not $Fingerprint -and $known.fingerprint) { $Fingerprint = $known.fingerprint }
    if (-not $Router) { Die "no router address (-Router http://<router>:11435)" }
    $Router = $Router.TrimEnd("/")
    $named = $Router; $Router = Add-Scheme $named
    if (-not $Router) { Die "${named}: write http:// or https:// before it (for example https://$named)" }
    Update-RootCertificates
    if ($Repair -and -not (Test-Path $keyFile)) { Die "-Repair: this machine has no slot key yet (run it with a code)" }
    if (-not $LanesUser -and $known.lanes_user) { $LanesUser = $known.lanes_user }
    if (-not $LanesUser) { Die "-LanesUser <account>: the non-admin Windows account the lanes and the gate's pipeline run as is required (D60). Make a standard account, sign in to it once, then run this again with -LanesUser <it>" }
    if (-not $lanesAcct) {
        $lanesAcct = Get-StudioAccount $LanesUser "-LanesUser"
        if ($studio -and $studio.Sid -eq $lanesAcct.Sid) { Die "-LanesUser: '$LanesUser' is the Studio account; the lanes run in a third account (D60)" }
    }
    # a lanes account named before and changed now loses what it was given here (below); slot.json
    # keeps its name (lanes_user_prev) until that is done, so a run stopped on the way does it later
    if ($known.lanes_user_prev) { $prevLanes = [string]$known.lanes_user_prev }
    elseif ($known.lanes_user -and [string]$known.lanes_user -ne $LanesUser) { $prevLanes = [string]$known.lanes_user }
    if ($prevLanes -eq $LanesUser) { $prevLanes = "" }
    if ($prevLanes) {
        try { $oldLanesSid = (New-Object Security.Principal.NTAccount($env:COMPUTERNAME, $prevLanes)).Translate([Security.Principal.SecurityIdentifier]).Value } catch { $oldLanesSid = "" }
    }
    # v0.181.354 (D62, A-M2): the same for the Studio account (slot.json keeps studio_user and
    # its SID since this release): one named before and changed now (another account, the same
    # name made again, or none: a run without -StudioUser undoes Studio here) loses its grants,
    # its client and its task (below); studio_user_prev and studio_sid_prev stay in slot.json
    # until that is done. A slot.json from before this release names no Studio account: nothing
    # to take away then (named in the release notes)
    $studioChange = Get-StudioChange $known $studio
    $prevStudio = $studioChange.Name
    $oldStudioSid = $studioChange.Sid
    # an account never changes between the two roles in one run: what the old role was given
    # (its grants, its client) is taken away at the end, from the new role too
    if ($oldStudioSid -and $oldStudioSid -eq $lanesAcct.Sid) {
        Die "-LanesUser: '$LanesUser' was this slot's Studio account until now. Run this first with the lanes account it had (and -StudioUser naming another account, or none), then again with -LanesUser $LanesUser"
    }
    if ($oldLanesSid -and $studio -and $oldLanesSid -eq $studio.Sid) {
        Die "-StudioUser: '$StudioUser' was this slot's lanes account until now. Run this first with -LanesUser naming its new lanes account and without -StudioUser, then again with -StudioUser $StudioUser"
    }

    # this installer must match the router's release (as setup-host.sh): the router's own copy
    # runs instead, before a code is asked for (a code works once)
    # (this copy and its SHA256SUMS always come from GitHub: the router is not trusted yet)
    if (-not $Matched) {
        $rv = [string](Invoke-Helper @("health"))
        # v0.181.355 (fix round 2): 11 = an unattended run met the certificate question (no
        # -Fingerprint, and slot.json names none): named, never "the release could not be read"
        if ($Unattended -and $LASTEXITCODE -eq 11) { Die "the router's certificate (no -Fingerprint, and slot.json names none) needs an answer: run install\slot.ps1 -Repair by hand" }
        # v0.181.351 (A-H3): a release number only, before it goes into a URL (a forged "x/../"
        # would fetch another repository's script and run it here, elevated)
        if ($rv -and $rv -cnotmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') { Die "the router's release is not a release number (n.n.n): '$(Format-Shown $rv)'. Stopped, nothing fetched" }
        # v0.181.355 (fix F12): an unattended run (the slot's self-upgrade) only upgrades: the
        # router's release must be newer than this slot's scripts (bin\.release), else it stops
        # here, before the enrolment, Foundry or the clients change. A run by hand repairs as before
        if ($Unattended) {
            if (-not $rv) { Die "the router's release could not be read: nothing to upgrade (run install\slot.ps1 -Repair by hand to repair it)" }
            $curRelease = ""
            $curFile = Join-Path $Root "bin\.release"
            try {
                if (Test-Path -LiteralPath $curFile -PathType Leaf) {
                    $curRelease = ([string](@([IO.File]::ReadAllLines($curFile, $Utf8)) | Select-Object -First 1)).Trim()
                }
            } catch { $curRelease = "" }
            if ($curRelease -cmatch '^\d+\.\d+\.\d+$' -and ([version]$rv.Trim()) -le ([version]$curRelease)) {
                Die "the router's release v$rv is not newer than this slot's v${curRelease}: nothing to upgrade (run install\slot.ps1 -Repair by hand to repair it)"
            }
        }
        if ($rv) {
            $new = Join-Path $work "slot.ps1"
            $runNew = $false
            try {
                Invoke-WebRequest -UseBasicParsing -OutFile $new `
                    "https://raw.githubusercontent.com/Vipast82/foundry-router/v$rv/install/slot.ps1"
                try { Invoke-WebRequest -UseBasicParsing -OutFile (Join-Path $work "pins.env") `
                    "https://raw.githubusercontent.com/Vipast82/foundry-router/v$rv/install/pins.env" } catch {
                    # v0.181.356 (sums): no part of a failed download is left for the copy to read
                    Remove-Item -Force -LiteralPath (Join-Path $work "pins.env") -ErrorAction SilentlyContinue }
                if ((Get-FileHash $new).Hash -ne (Get-FileHash $PSCommandPath).Hash) { $runNew = $true }
            } catch { Warn "could not fetch the router's installer v$rv ($($_.Exception.Message)): carrying on with this one" }
            # v0.181.355 (fix round 2): the router's copy runs in its own try. An error that ends
            # it is this run's stop (exit 1, named), never a fall back to this older installer,
            # which would repair again and exit 0
            if ($runNew) {
                # v0.181.356 (sums): the copy and its pins.env are checked against the release's
                # SHA256SUMS here, outside the fetch's try (a stop is this run's, never "carrying
                # on with this one"), before the copy runs; only a copy that differs from this file
                Test-PublishedHash $new $rv "install/slot.ps1" $SlotSumsFrom ([string]$env:FOUNDRY_SETUP_SHA256)
                Test-PublishedPins (Join-Path $work "pins.env") $rv
                Write-Host "   this installer is not the router's (v$rv): running v$rv's installer"
                $params = @{} + $PSBoundParameters
                $params["Router"] = $Router
                $params["Matched"] = $true
                $newRc = 1
                try {
                    & $new @params
                    $newRc = $LASTEXITCODE
                } catch {
                    $why = ([string]$_.Exception.Message -replace '[^\x20-\x7e]', ' ').Trim()
                    if ($why.Length -gt 300) { $why = $why.Substring(0, 300) }
                    Die "the router's installer v$rv stopped with an error: $why"
                }
                exit $newRc
            }
        }
    }

    # ------------------------------------------------------------------------------ 2. enroll
    $keysChanged = $false
    if ($Repair -or ($enrolled -and -not $CodeFile)) {
        $code = ""
        if (-not $Repair) {
            # v0.181.354 (D62, A-L9): Read-SecretCode zeroes the code's unmanaged copy
            $code = Read-SecretCode "Enrollment code to re-enrol, or Enter to repair / upgrade this slot"
        }
    } elseif ($CodeFile) {
        $code = (Get-Content -Raw -Encoding UTF8 $CodeFile).Trim()
    } else {
        $code = Read-SecretCode "One-time code from Access -> Machines (FNDR-XXXX-XXXX-XXXX)"
    }
    if ($code) {
        Say "2/8 enrollment"
        if (@($ReleaseSigners | Where-Object { ([string]$_).Trim() }).Count -gt 0 -and -not $repoGiven) {
            # v0.181.365 (R2b): the code works once, and Foundry's own signature check comes after
            # the enrolment: a release that is not signed (or still being built) stops here first
            $first = [string](Invoke-Helper @("release"))
            if ($first -cmatch '^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}\z') {
                Write-Host "   v${first}: its signature is checked before the code is used (after a stop here the same code still works)"
                if (-not (Get-ReleaseSums $first) -and $env:FOUNDRY_ALLOW_UNVERIFIED -ne "1") {
                    Die "cannot read v$first's SHA256SUMS (a release's files appear a few minutes after its tag): stopped, nothing changed, the code is not used"
                }
            }
        }
        $env:CODE = $code
        Invoke-Helper @("enroll")
        $rc = $LASTEXITCODE
        Remove-Item Env:CODE -ErrorAction SilentlyContinue
        $code = $null
        if ($rc -eq 11) { Die "the router's certificate (no -Fingerprint) needs an answer: run install\slot.ps1 -Repair by hand" }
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
        # v0.181.355 (slot upgrade): 11 = an unattended run met the certificate question
        if ($rc -eq 11) { Die "the router's certificate (no -Fingerprint, and slot.json names none) needs an answer: run install\slot.ps1 -Repair by hand" }
        if ($rc -ne 0) { Die "could not read this slot's enrolment from the router" }
    } else {
        Die "no enrollment code"
    }
    $slot = [string](Invoke-Helper @("get", "slot"))
    $project = [string](Invoke-Helper @("get", "project"))
    $version = [string](Invoke-Helper @("get", "router_version"))
    $pinned = [string](Invoke-Helper @("get", "tls_pinned"))
    $trusted = [string](Invoke-Helper @("get", "tls_trusted")) -eq "True"
    if ($slot -notmatch "^[A-Za-z0-9_-]{1,64}$") { Die "the router's slot id is not usable: '$(Format-Shown $slot)'" }
    if (-not $Fingerprint) { $Fingerprint = $pinned }    # confirmed by you at the enrolment
    $game = Get-GameName $project
    # v0.181.351 (A-H3, A-L4): every value from the router that goes into a URL, a path or
    # slot.env is checked here, right after the enrolment and before any use: the release (a git
    # tag, a clone's branch, the URL of the router's installer), the project and the game (the
    # mirror, the lane store, slot.env)
    if ($version -notmatch '^\d+\.\d+\.\d+$') { Die "the router's release is not a release number (n.n.n): '$(Format-Shown $version)'" }
    if ($project -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$' -or $game -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$') {
        Die "the router named an unexpected project or game ('$(Format-Shown $project)' / '$(Format-Shown $game)')"
    }
    if ($pinned -and $pinned -notmatch '^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){31}$') { Die "the router's certificate fingerprint is not a SHA-256: '$(Format-Shown $pinned)'" }
    # v0.181.351 (review): who may log in, checked here, before anything past the enrolment
    # changes (the spec check, sshd, the accounts, the folders). sshd (step 3) lets only the
    # account running this installer and the lanes account log in; the coordinator logs in as the
    # slot's admin account the router names (ssh_user: Access -> Machines, the slot's ssh user).
    # Another account here would lock the coordinator out. A router older than v0.181.351 names
    # none: stopped too. Names lower case (Windows OpenSSH's rule), checked and quoted in sshd_config
    $meParts = $lanesAcct.MeName.Split("\")
    $meUser = $meParts[-1].ToLowerInvariant()
    $meDom = if ($meParts.Count -gt 1) { $meParts[0] } else { "" }
    $sshAdmin = if (-not $meDom -or $meDom -ieq $env:COMPUTERNAME) { $meUser } else { "$($meDom.ToLowerInvariant())\$meUser" }
    $sshLanes = $LanesUser.ToLowerInvariant()
    if ($sshAdmin -notmatch '^([a-z0-9][a-z0-9_.-]{0,14}\\)?[a-z0-9][a-z0-9 _.-]{0,19}$') {
        Die "this account's name '$(Format-Shown $sshAdmin)' cannot be written into sshd_config's AllowUsers (letters, digits, space, _ . - only): run the installer as an administrator account with such a name"
    }
    if ($sshLanes -notmatch '^[a-z0-9][a-z0-9_.-]{0,19}$') { Die "-LanesUser: '$LanesUser' cannot be written into sshd_config's AllowUsers" }
    # v0.181.351 (check of the fixes): with a code, the enrolment already replaced the slot key
    # and the router dropped the lanes key, so the lanes account pulls nothing until a full run
    $stopLeft = "Nothing else changed (the enrolment and the lock of $Root stay; -Repair uses that enrolment)"
    if ($keysChanged) { $stopLeft += ". With a code, the slot key is new and the lanes account's key no longer works: its pulls fail until this installer runs to the end" }
    $routerAdmin = ([string](Invoke-Helper @("get", "ssh_user"))).Trim()
    if (-not $routerAdmin) {
        Die "the router's answer names no admin account for this slot (ssh_user): the router is older than v0.181.351. Upgrade the router, then run this again. $stopLeft"
    }
    if ($routerAdmin -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$') { Die "the router's admin account for this slot is not an account name: '$(Format-Shown $routerAdmin)'. $stopLeft" }
    if ($routerAdmin.ToLowerInvariant() -ne $sshAdmin) {
        Die "the coordinator logs in to this slot as '$routerAdmin' (the slot's ssh user on Access -> Machines), but this installer runs as '$(Format-Shown $lanesAcct.MeName)'. sshd will let only the account running the installer and the lanes account log in, so the coordinator would be locked out. Run the installer as $routerAdmin, or have an admin change the slot's admin account on Access -> Machines, then run this again. $stopLeft"
    }
    # v0.181.351 (review): the lanes account the router keeps for this slot (settings.lanes_user,
    # set by the first ready; only an admin changes it, on Access -> Machines). Another one here
    # would be refused by the ready at the end, after ssh, the grants and the clients had moved
    # to it: stopped now instead, before step 3
    $routerLanes = ([string](Invoke-Helper @("get", "settings.lanes_user"))).Trim()
    if ($routerLanes -and $routerLanes.ToLowerInvariant() -ne $sshLanes) {
        Die "the router keeps '$(Format-Shown $routerLanes)' as this slot's lanes account, not '$LanesUser'. To change it, an admin changes it on Access -> Machines (the slot's Settings) first; else run this again with -LanesUser $(Format-Shown $routerLanes). $stopLeft"
    }
    # v0.181.363 (R5b): the router's release sources, read once for the spec check's copy (2b)
    # and for Foundry's clone or fetch (4), here: before slot.json and specs.json are
    # written, the slot lock is taken or a client is stopped. $Repo is then the checked
    # repository in $work, and the git commands stay the same. With -Repo given: not read
    $origin = $Repo
    if (-not $repoGiven) {
        $list = [string](Invoke-Helper @("get", "release_sources"))
        Test-Exit "reading the router's release sources"
        $from = Read-ReleaseSources $version $list ([bool]$pinned -or $trusted) "$stopLeft." -Unattended:$Unattended
        $list = $null
        if ($from) { $Repo = $from }
    }
    # v0.181.347 (D60): the lanes account's keys (slot-keys-win.py keeps them), in ProgramData
    # where only administrators and SYSTEM write (sshd reads them there for that account alone);
    # never in its profile, where the account itself could add keys or plant a link
    $lanesAk = "C:\ProgramData\ssh\foundry_lanes_keys"
    $sj = @{ router = $Router; fingerprint = $pinned; slot = $slot; project = $project;
             lanes_user = $LanesUser; lanes_keys = $lanesAk }
    if ($prevLanes) { $sj.lanes_user_prev = $prevLanes }
    # v0.181.354 (D62, A-M2): the Studio account and its SID (a later run that names another one,
    # or none, takes this one's grants, client and task away); a pending change keeps the old one
    # as studio_user_prev / studio_sid_prev until that is done
    $sj.studio_user = $(if ($studio) { $studio.Name } else { "" })
    $sj.studio_sid = $(if ($studio) { $studio.Sid } else { "" })
    if ($oldStudioSid -or $prevStudio) { $sj.studio_user_prev = $prevStudio; $sj.studio_sid_prev = $oldStudioSid }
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
    # v0.181.354 (D62, A-L7): the SYSTEM key sync's own form of a key (slot-keys-win.py), not a
    # prefix: a key with a line break in it would write a line without the mark
    $keys = @(Select-PubKeys $keysJson)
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
    $sshdExe = Join-Path $env:SystemRoot "System32\OpenSSH\sshd.exe"
    # v0.181.351 (C-1, A-M3): only this (admin, upkeep) account and the lanes account log in over
    # ssh, and never with a password: a managed block at the very top of sshd_config, before any
    # Match (sshd keeps the first value it reads for a keyword, so nothing below overrides it).
    # The Studio account and every other account can no longer ssh, whatever keys they keep in
    # their own ~\.ssh. Names lower case (Windows OpenSSH's rule), quoted, and checked first
    # (the two names, $sshAdmin and $sshLanes, were checked right after the enrolment)
    $cfgOld = if (Test-Path $sshdCfg) { [IO.File]::ReadAllText($sshdCfg) } else { "" }
    $cfgBody = [regex]::Replace($cfgOld, "(?s)\r?\n?# foundry-lanes begin.*?# foundry-lanes end[^\n]*\n?", "")
    $cfgBody = [regex]::Replace($cfgBody, "(?s)# foundry-global begin.*?# foundry-global end[^\n]*\n?", "")
    $cfgNew = "# foundry-global begin (install/slot.ps1, v0.181.351: only the admin and the lanes account log in, never with a password; kept by Foundry)`r`n" +
        "AllowUsers `"$sshAdmin`" `"$sshLanes`"`r`n" +
        "PasswordAuthentication no`r`n" +
        "ChallengeResponseAuthentication no`r`n" +
        "# foundry-global end`r`n" +
        $cfgBody.Trim() +
        "`r`n`r`n# foundry-lanes begin (install/slot.ps1, D60: the lanes account's keys; kept by Foundry)`r`n" +
        "Match User $sshLanes`r`n" +
        "    AuthorizedKeysFile __PROGRAMDATA__/ssh/foundry_lanes_keys`r`n# foundry-lanes end`r`n"
    # v0.181.351 (review): ChallengeResponseAuthentication, not KbdInteractiveAuthentication: the
    # latter is unknown to OpenSSH before 8.7 (sshd -t would refuse the file), and newer releases
    # take the old name as its alias
    $cfgSshChanged = ($cfgNew -ne $cfgOld)
    $why = ""
    if ($cfgSshChanged) {
        if ($cfgOld) { Copy-Item -Force $sshdCfg "$sshdCfg.foundry-bak" }
        [IO.File]::WriteAllText($sshdCfg, $cfgNew, $Utf8)
        & $sshdExe -t
        if ($LASTEXITCODE -ne 0) { $why = "sshd -t refused it (see its line above: it may name another problem)" }
    }
    if (-not $why) {
        # what sshd will use for each of the two accounts, on every run (also when this run left
        # the file as it was): -C applies the Match blocks as for their logins, so one of yours
        # that turns password login back on is seen. No password, no keyboard-interactive login,
        # and no account allowed but these two (an AllowUsers line of yours below adds to the
        # list: named here, never kept). -T itself failing stops the run too
        foreach ($sshWho in @($sshAdmin, $sshLanes)) {
            $eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
            $dump = @(); $dumpRc = -1
            try { $dump = @(& $sshdExe -T -C "user=$sshWho,host=localhost,addr=127.0.0.1" 2>$null); $dumpRc = $LASTEXITCODE } catch { $dumpRc = -1 } finally { $ErrorActionPreference = $eap }
            $dumpL = @($dump | ForEach-Object { ([string]$_).Trim().ToLowerInvariant() })
            $allowed = @($dumpL | Where-Object { $_ -match '^allowusers ' } | ForEach-Object { $_.Substring(11).Trim().Trim('"') })
            $extra = @($allowed | Where-Object { @($sshAdmin, $sshLanes) -notcontains $_ })
            $kbd = @($dumpL | Where-Object { $_ -match '^(kbdinteractiveauthentication|challengeresponseauthentication) ' })
            if ($dumpRc -ne 0) { $why = "sshd -T -C user=$sshWho did not run (exit $dumpRc)" }
            elseif (@($dumpL | Where-Object { $_ -eq "passwordauthentication no" }).Count -ne 1) { $why = "sshd -T says $sshWho may log in with a password (a Match block or line of its own turns it on: remove it)" }
            elseif ($kbd.Count -eq 0 -or @($kbd | Where-Object { $_ -notmatch ' no$' }).Count -gt 0) { $why = "sshd -T says $sshWho may log in with keyboard-interactive (a password prompt: a Match block or line of its own turns it on: remove it)" }
            elseif ($allowed.Count -eq 0) { $why = "sshd -T names no AllowUsers for $sshWho" }
            elseif ($extra.Count -gt 0) { $why = "it also allows $(($extra | ForEach-Object { Format-Shown $_ }) -join ', ') (an AllowUsers line of its own: remove it)" }
            if ($why) { break }
        }
    }
    $global:LASTEXITCODE = 0
    if ($why) {
        if ($cfgSshChanged) {
            if ($cfgOld) { [IO.File]::WriteAllText($sshdCfg, $cfgOld, $Utf8) } else { Remove-Item -Force $sshdCfg }
            Die "$sshdCfg with Foundry's blocks (AllowUsers, no password; the lanes account's Match block): $why. Put back as it was"
        }
        Die "$sshdCfg (as this run found it, with Foundry's blocks): $why. Fix it, then run this again"
    }
    # The coordinator's slot commands are POSIX shell (cat, df, git over ssh): make Git for
    # Windows' bash the ssh shell, so a Windows slot answers them as a Linux slot does (C:/ paths
    # work there, and git-upload-pack / git-receive-pack are on its PATH)
    $bash = Join-Path $env:ProgramFiles "Git\bin\bash.exe"
    if (-not (Test-Path $bash)) { Die "Git for Windows' bash was not found at $bash" }
    New-Item -Path "HKLM:\SOFTWARE\OpenSSH" -Force | Out-Null
    New-ItemProperty -Path "HKLM:\SOFTWARE\OpenSSH" -Name DefaultShell -Value $bash -PropertyType String -Force | Out-Null
    Restart-Service sshd
    Ok "$(@($keys).Count) workstation key(s) allowed (this account and $LanesUser, the only accounts that log in; no password); sshd running with bash as its shell"

    # ------------------------------------------------------------------------------ 4. Foundry
    Say "4/8 Foundry v$version"
    $app = Join-Path $Root "app"
    $venv = Join-Path $Root "venv"
    $py = Join-Path $venv "Scripts\python.exe"
    # v0.181.354 (D62, A-L1): the slot lock (the one foundry-slot reseed and the gate take) from
    # here to the client restarts (7/8): no gate or reseed starts between the idle check below
    # and the restarts. Let go after the Studio account's step, and in the run's finally
    if (-not (Enter-SlotLock)) {
        Die "the slot is busy: its slot lock ($slotDir\.slot.lock.d) was held for 5 minutes (a gate or a reseed runs): run this again (-Repair) when it is idle. Foundry was not moved"
    }
    $running = $false
    try { $null = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "http://127.0.0.1:47811/api/status" -ErrorAction Stop; $running = $true } catch {
        # 401/403 still means a client answers on the port
        if ($_.Exception.Response) { $running = $true }
    }
    if (-not (Test-Path (Join-Path $app ".git"))) {
        & git clone -q $Repo $app
        Test-Exit "git clone $Repo"
        if ($Repo -ne $origin) { & git -C $app remote set-url origin $origin; Test-Exit "git remote set-url origin" }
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
            # v0.181.354 (D62, B-07a/A-L2): foundry-slot idle counts only this account's processes
            # (a lanes or Studio account's process no longer blocks an upgrade): it sees gates and
            # reseeds (their busy markers; the slot lock is held by this run already), never a
            # lane session or a Studio MCP session, which the restart below stops. v0.181.355 (fix
            # F3): under the slot's self-upgrade, its own busy marker is skipped (slot-upgrade.ps1
            # gives this run FOUNDRY_SLOT_UPGRADE_MARK, the marker's owner; bash inherits it)
            & $bash -lc "'$fs' idle" | Out-Null
            if ($LASTEXITCODE -ne 0) { Die "the slot is busy (a gate or a reseed runs: its busy marker, or a process of this account; or foundry-slot idle failed): run this again (-Repair) when it is idle. Foundry was not moved" }
            Warn "the Foundry Clients restart now to move Foundry to v${version}: the idle check waits only for gates and reseeds (their busy markers and the slot lock), so a lane session or a Studio MCP session of this slot's owner that runs now is stopped by the restart (run this when the slot is idle)"
            $lanesRan = "$((Get-ScheduledTask -TaskName "Foundry lanes client" -ErrorAction SilentlyContinue).State)" -eq "Running"
            # (never an earlier account's: that one stays off)
            if ($lanesRan -and -not $NoStart -and -not $oldLanesSid) { [void]$StoppedTasks.Add("Foundry lanes client") }
            $null = Stop-SignInClient $venv $lanesAcct.Sid
            Stop-ScheduledTask -TaskName "Foundry lanes client" -ErrorAction SilentlyContinue
            $null = Stop-SignInClient $venv
            if ($oldLanesSid) { $null = Stop-SignInClient $venv $oldLanesSid }
            # v0.181.354 (D62, A-M2): a Studio account this run no longer names: its client stops
            # for good (its task goes below)
            if ($oldStudioSid) { $null = Stop-SignInClientOf $venv $oldStudioSid }
            # the Studio account's client runs from the same venv and app: it starts again below
            if ($studio) { $studioStopped = Stop-SignInClientOf $venv $studio.Sid }
            if ($studioStopped -and -not $oldStudioSid) { [void]$StoppedTasks.Add("Foundry Studio client") }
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
    # v0.181.351 (A-M5): exact versions. pip itself at $PipVersion; Foundry's dependencies held
    # by a constraints file made here: the release's requirements.txt lines with an exact
    # version (extras dropped: pip takes none in a constraint) and this installer's pins for
    # the client's own ($PipPins, which a requirements.txt line replaces). Their own
    # dependencies are not pinned here (named in the release notes)
    & $py -m pip install -q --disable-pip-version-check "pip==$PipVersion"
    Test-Exit "pip install pip==$PipVersion" -Soft
    $cons = Join-Path $work "constraints.txt"
    $pinsPip = [ordered]@{}
    foreach ($k in $PipPins.Keys) { $pinsPip[$k] = $PipPins[$k] }
    $req = Join-Path $app "requirements.txt"
    if (Test-Path -LiteralPath $req) {
        foreach ($ln in [IO.File]::ReadAllLines($req)) {
            if ($ln -match '^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)(\[[^\]]*\])?\s*==\s*([0-9][0-9A-Za-z.+!-]*)\s*(#.*)?$') {
                $pinsPip[$Matches[1].ToLowerInvariant().Replace("_", "-")] = $Matches[3]
            }
        }
    }
    [IO.File]::WriteAllLines($cons, [string[]]@($pinsPip.Keys | ForEach-Object { "$_==$($pinsPip[$_])" }), $Utf8)
    & $py -m pip install -q --disable-pip-version-check -c $cons -e "$app[client]"
    Test-Exit "pip install Foundry (exact versions: $cons)"
    if (-not $SkipTools) {
        # npm: the exact versions in install\pins.env, checked against the registry's integrity.
        # --ignore-scripts where the package works without its install script: Kilo's postinstall
        # does nothing on Windows (its bin\kilo finds @kilocode/cli-windows-x64 itself). OpenCode
        # needs its postinstall (it copies the Windows binary over the 229-byte bin\opencode.exe
        # placeholder): kept, at its exact version (named in the release notes)
        foreach ($p in @(@("@kilocode/cli", $Pins.KILO_VERSION, $Pins.KILO_INTEGRITY, $true),
                         @("@opencode/cli", $Pins.OPENCODE_VERSION, $Pins.OPENCODE_INTEGRITY, $false))) {
            if ([string]$p[1] -notmatch '^\d+\.\d+\.\d+$') { Die "install\pins.env: $($p[0]) is not pinned to an exact version ($($p[1]))" }
            $got = (& npm view "$($p[0])@$($p[1])" dist.integrity) | Select-Object -First 1
            Test-Exit "npm view $($p[0])@$($p[1])"
            if ([string]$got -ne $p[2]) { Die "npm's $($p[0])@$($p[1]) does not have the pinned integrity (install\pins.env)" }
            # v0.181.347 (D60): in C:\Foundry\npm, which every account reads (npm -g alone puts
            # them in this account's profile, where the lanes account's client finds nothing)
            $npmArgs = @("install", "-g", "--save-exact", "--prefix", (Join-Path $Root "npm"))
            if ($p[3]) { $npmArgs += "--ignore-scripts" }
            & npm @npmArgs "$($p[0])@$($p[1])" | Out-Null
            Test-Exit "npm install $($p[0])@$($p[1])"
        }
        # v0.181.353 (D62): Rokit outside any profile
        Install-Rokit $Pins.ROKIT_VERSION $Pins.ROKIT_WINDOWS_SHA256
    } elseif (-not (Test-Path -LiteralPath (Join-Path $Root "tools\rokit.exe"))) {
        Warn "-SkipTools: no $Root\tools\rokit.exe yet, so the gate's checkout cannot install the game's tools: run this again without -SkipTools"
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
                   (Join-Path $slotDir "work"), (Join-Path $slotDir "state"),
                   (Join-Path $slotDir "rokit")) { Assert-NoReparse $d }
    # v0.181.351 (review): the relay folder too (the Studio account writes below it), before the
    # recursive /setowner below walks it
    Assert-NoReparse (Join-Path $slotDir "relay") "the Studio account"
    & icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null
    Test-Exit "icacls $Root /setowner"
    & icacls $Root /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" `
        "*S-1-5-32-545:(OI)(CI)RX" | Out-Null
    Test-Exit "icacls $Root"
    $workDir = Join-Path $slotDir "work"
    $stateDir = Join-Path $slotDir "state"
    # v0.181.353 (D62): the lanes account's Rokit home (ROKIT_ROOT; slot-checkout and push-check)
    $rokitHome = Join-Path $slotDir "rokit"
    New-Item -ItemType Directory -Force -Path $workDir, $stateDir, $rokitHome | Out-Null
    # the checkout's marks moved into state\ (v0.181.347): an earlier release's go along
    foreach ($m in ".foundry-sync", ".reseeded") {
        $oldMark = Join-Path $slotDir $m
        if ((Test-Path $oldMark) -and -not (Test-Path (Join-Path $stateDir $m))) { Move-Item -Force $oldMark $stateDir }
        elseif (Test-Path $oldMark) { Remove-Item -Force $oldMark }
    }
    foreach ($d in $lanes, $workDir, $stateDir, $rokitHome) {
        # v0.181.354 (D62, A-M1): nothing inherited from C:\Foundry (Users' read goes): only
        # administrators, SYSTEM and the lanes account. Every other entry of its own on the folder
        # goes too: this account's (an earlier release gave its client the lanes; the lanes
        # account has them now) and an earlier lanes account's. The link walk first
        Close-AccountFolder $d @($lanesAcct.Sid)
        # v0.181.351 (review): a file the lanes account cannot remove keeps the folder from being
        # empty (an empty folder it adds files to could be made a junction)
        # (after the link walk and the close: the keep file is administrators', Users read)
        Set-KeepFile $d
        # v0.181.351 (A-H2): the lanes account writes below these folders, never the folders
        # themselves (no DELETE, no WRITE_DAC on them: it can neither replace one nor make it a
        # junction); slot-checkout still makes and replaces the game copies in work, the lane
        # store and the lanes' worktrees go in lanes, the marks in state.
        # v0.181.354 (D62, B-07c): state holds only the marks: files, no folder (-FilesOnly)
        if ($d -eq $stateDir) { Grant-AccountFolder $d $lanesAcct.Sid -FilesOnly } else { Grant-AccountFolder $d $lanesAcct.Sid }
    }
    # v0.181.354 (D62, A-M1): the game mirrors (studio-slot\<game>.git, written by administrators
    # only: the coordinator's pushes over the admin's ssh) inherit nothing either: administrators
    # and SYSTEM full, the lanes account read (the game copies and the lane store borrow their
    # objects), nobody else. Never a link (/L; administrators alone write in them, so no walk).
    # foundry.git (Foundry's own code, public, its objects hard-linked into the slot's Foundry
    # checkout, which every account reads) keeps C:\Foundry's
    foreach ($m in @(Get-ChildItem -LiteralPath $slotDir -Directory -Filter "*.git" -Force |
                     Where-Object { $_.Name -ine "foundry.git" })) {
        if ($m.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Die "$($m.FullName) is a link (junction or symbolic link): remove it, then run this again"
        }
        & icacls $m.FullName /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" `
            "*$($lanesAcct.Sid):(OI)(CI)RX" /L | Out-Null
        Test-Exit "icacls $($m.FullName)"
        $mOther = @((Get-Acl -LiteralPath $m.FullName).GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]) |
                    Where-Object { $_.AccessControlType -eq "Allow" } | ForEach-Object { $_.IdentityReference.Value } |
                    Where-Object { @("S-1-5-32-544", "S-1-5-18", $lanesAcct.Sid) -notcontains $_ } | Select-Object -Unique)
        foreach ($o in $mOther) {
            & icacls $m.FullName /remove:g "*$o" /L /C /Q | Out-Null
            Test-Exit "icacls $($m.FullName) /remove:g $o"
        }
    }
    # v0.181.351 (item 2): the lanes account no longer reads the slot key (it could speak for the
    # slot: /ready, host keys, the enrolment); an earlier release's grant goes, and any other
    # account's entry on it too. Its own pulls use the lanes key (step 8: lanes-key.txt)
    # v0.181.351 (review): an earlier release (v0.181.347 to .350) let the lanes account read it:
    # the key itself is not changed here, so the end of the run says to make a new code
    $slotKeyReaders = @(Limit-FileAccess $keyFile @("S-1-5-32-544", "S-1-5-18", $lanesAcct.Me))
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
    # however often this runs (--replace-all with a value pattern adds it when missing). Only
    # that account: the admin keeps git's ownership check on the folders it writes in.
    # v0.181.353 (D62): account-setup.ps1 writes it again in a fresh profile
    $gitExe = (Get-Command git -ErrorAction Stop).Source
    $rc = Invoke-AsAccount $lanesAcct @("config", "--global", "--replace-all", "safe.directory", "C:/Foundry/*", "^C:/Foundry/\*$") $gitExe
    if ($rc -ne 0) { Warn "$LanesUser's git did not trust C:/Foundry/* (exit ${rc}: a broken .gitconfig of $LanesUser, or Task Scheduler cannot run as it): its checkouts fail until it is fixed" }
    # v0.181.353 (D62, review): that account's own ROKIT_ROOT and user Path (its client's Rojo,
    # the lanes' toolchain jobs and the gate's commands over ssh find rokit and its tools in
    # C:\Foundry; account-setup.ps1 writes them again in a fresh profile). Windows PowerShell by
    # its full path, the command encoded (nothing read from a file another account writes)
    $winPs = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes((Get-RokitEnvCommand $Root)))
    $rc = Invoke-AsAccount $lanesAcct @("-NoProfile", "-NonInteractive", "-EncodedCommand", $enc) $winPs
    if ($rc -ne 0) { Warn "$LanesUser's ROKIT_ROOT and Path were not set (exit ${rc}: Task Scheduler cannot run as it?): its Rojo, lane toolchain and gate commands cannot find rokit's tools until it is fixed" }
    $store = Join-Path $lanes "$project.git"
    if (-not (Test-Path $store)) {
        # v0.181.379: a copy with a shortened history is borrowed from by hand (`clone --shared` would
        # copy all of it instead): setup-host.sh's lane_store
        $edge = Join-Path $mirror "shallow"
        if ((Test-Path $edge) -and (Get-Item $edge).Length -gt 0) {
            & git init -q --bare $store; Test-Exit "git init $store"
            $objects = (Join-Path $mirror "objects").Replace("\", "/")
            [IO.File]::WriteAllText((Join-Path $store "objects\info\alternates"), "$objects`n", (New-Object Text.UTF8Encoding $false))
            Copy-Item $edge (Join-Path $store "shallow")
            & git -C $store config receive.shallowUpdate true; Test-Exit "git config in $store"
            & git -C $store remote add origin $mirror; Test-Exit "git remote add in $store"
            & git -C $store fetch -q origin "+refs/heads/*:refs/heads/*"; Test-Exit "git fetch from $mirror" -Soft
        } else {
            & git clone -q --bare --shared $mirror $store
            if ($LASTEXITCODE -ne 0) { & git init -q --bare $store; Test-Exit "git init $store" }
        }
    }
    Ok "copy $mirror; lane store $store"
    # v0.181.343 (Windows slot parity D49 W1): the project this slot serves, for the
    # coordinator's ssh commands (an ssh shell has no container environment: slots.py guard_sh
    # reads slot.env), and slot-proc (the busy check and stop by command line) in C:\Foundry\bin
    # (the project and the game were checked right after the enrolment: v0.181.351, A-L4)
    # v0.181.346 (D49 W3): the router and its pinned certificate too (empty = the normal check;
    # neither is a secret), for slot-secrets before each gate and after a reseed (foundry-slot reseed changes the project)
    # v0.181.347 (D60): the lanes account (foundry-slot's push-check runs only as it)
    [IO.File]::WriteAllText((Join-Path $slotDir "slot.env"),
        ("FOUNDRY_SLOT=$slot`nSLOT_PROJECT=$project`nFOUNDRY_PROJECT=$project`nSLOT_GAME=$game`n" +
         "FOUNDRY_URL=$Router`nFOUNDRY_TLS_FINGERPRINT=$pinned`n" +
         "LANES_USER=$LanesUser`n" +
         # v0.181.348 (D61): the Studio account `foundry-slot reseed --signout` resets
         "STUDIO_USER=$(if ($studio) { $studio.Name } else { '' })`n"), $Utf8)
    $bin = Join-Path $Root "bin"
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    # v0.181.354 (fix A354-5): the scripts' release is written only at the very end of a
    # complete run, beside the complete-run mark. The old one is removed here, before the
    # scripts are replaced: a run that stops after this shows "scripts: unknown" (the
    # coordinator flags it and the router's move gate refuses the slot until a run goes to the
    # end), never this release for a half-done install nor an older one for scripts no longer
    # there. A removal that fails stops the run. (.release: this run's $version, at the end)
    $releaseFile = Join-Path $bin ".release"
    if (Test-Path -LiteralPath $releaseFile) { Remove-Item -LiteralPath $releaseFile -Force -ErrorAction Stop }
    Copy-Item -Force (Join-Path $app "contrib\studio-slot\windows\slot-proc") (Join-Path $bin "slot-proc")
    # v0.181.344 (D58): the Studio MCP wrappers the coordinator's sessions start over ssh; they
    # reach Studio through the Foundry Client's relay (studio.mcp_relay)
    # v0.181.345 (D49 W2): slot-checkout and studio-reopen, the gate's (Studio through the
    # Studio account's client)
    # v0.181.346 (D49 W3): foundry-slot (status, idle, reseed, doctor: the coordinator's slot
    # pool and upkeep) and slot-secrets (the slot's settings before each gate)
    # v0.181.348 (D61): studio-reset.ps1 (foundry-slot reseed --signout runs it, elevated)
    # v0.181.353 (D62): account-setup.ps1 (foundry-slot reseed runs it, elevated, after a
    # change of user: both accounts' settings written again in their fresh profiles)
    foreach ($w in "studio-mcp-official", "robloxstudio-mcp", "slot-checkout", "studio-reopen",
                   "foundry-slot", "slot-secrets", "studio-reset.ps1", "account-setup.ps1") {
        Copy-Item -Force (Join-Path $app "contrib\studio-slot\windows\$w") (Join-Path $bin $w)
    }
    # v0.181.351 (A-L8): account-check.ps1 (foundry-slot status prints its line for the lanes
    # account; the coordinator gives the slot lane work only while it says "standard")
    Copy-Item -Force (Join-Path $app "contrib\studio-slot\windows\account-check.ps1") (Join-Path $bin "account-check.ps1")
    # v0.181.355 (slot upgrade): slot-upgrade.ps1 (foundry-slot upgrade registers the one-shot
    # task that runs it: this installer's -Repair -Unattended; foundry-slot status reads its
    # record)
    Copy-Item -Force (Join-Path $app "contrib\studio-slot\windows\slot-upgrade.ps1") (Join-Path $bin "slot-upgrade.ps1")
    Ok "slot.env ($project) and $bin\slot-proc, studio-mcp-official, robloxstudio-mcp, slot-checkout, studio-reopen, foundry-slot, slot-secrets, studio-reset.ps1, account-setup.ps1, account-check.ps1, slot-upgrade.ps1 (their release goes in .release when this run ends)"

    # ------------------------------------------------------------------------------ 6. secrets
    Say "6/8 secrets"
    $sec = Join-Path $Root "secrets"
    # v0.181.347 (D60): the lanes account's client and slot-secrets read and write them
    # (v0.181.351: the lanes account's own pulls, with its lanes key)
    Lock-LanesFolder $sec $lanesAcct.Sid
    # v0.181.351 (A-L10): this account's pulls (here and foundry-slot's, elevated, with the slot
    # key) go to C:\Foundry\studio-slot\admin-secrets, which only administrators and SYSTEM may
    # open: the elevated slot-secrets.py never reads, or removes names from, a manifest the
    # lanes account may rewrite (C:\Foundry\secrets\.slot-secrets.json)
    $adminSec = Join-Path $slotDir "admin-secrets"
    Lock-AdminFolder $adminSec
    $env:FOUNDRY_URL = $Router; $env:FOUNDRY_PROJECT = $project; $env:FOUNDRY_SLOT = $slot
    $env:SLOT_PROJECT = $project            # v0.181.306: the project this slot serves
    $env:FOUNDRY_TLS_FINGERPRINT = $pinned
    $env:FOUNDRY_SLOT_KEY_FILE = $keyFile; $env:FOUNDRY_SECRETS_DIR = $adminSec
    $env:FOUNDRY_SECRETS_ALLOW_DISK = "1"     # no tmpfs on Windows: a folder only administrators can read
    & $py (Join-Path $app "contrib\studio-slot\slot-secrets.py")
    Test-Exit "slot-secrets (Lanes: on for $slot on Access -> Machines?)" -Soft
    Remove-Item Env:FOUNDRY_SLOT_KEY_FILE, Env:FOUNDRY_SECRETS_DIR -ErrorAction SilentlyContinue
    foreach ($f in @("foundry_key_kilo.txt", "foundry_key_opencode.txt")) {
        if (-not (Test-Path (Join-Path $adminSec $f))) { Warn "no $f yet: press Lanes: on for $slot, then run this again" }
    }

    # ------------------------------------------------------------------------------ 7. client
    Say "7/8 the Foundry Client (lanes on, 127.0.0.1 only)"
    $laneDir = Join-Path $sec "lane"
    New-Item -ItemType Directory -Force -Path $laneDir | Out-Null      # as $sec (inherited)
    # v0.181.353 (review): never empty, so never a junction (as lanes, work, state and rokit)
    Assert-NoReparse $laneDir
    Set-KeepFile $laneDir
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
        $f = Join-Path $adminSec $p[1]      # v0.181.351: this account's own pull (step 6)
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
    # v0.181.353 (D62): what this run writes for both accounts, kept where only administrators
    # read it (no secret in it), so a change of user writes it again in their fresh profiles
    # (account-setup.ps1, run by foundry-slot reseed). The Studio account's file is written below
    $setupDir = Join-Path $slotDir "account-setup"
    Lock-AdminFolder $setupDir
    Write-Private (Join-Path $setupDir "lanes.json") ($want | ConvertTo-Json -Depth 6)
    Write-Private (Join-Path $setupDir "accounts.json") ([ordered]@{
        lanes_user = $LanesUser; lanes_sid = $lanesAcct.Sid
        studio_user = $(if ($studio) { $studio.Name } else { "" })
        studio_sid = $(if ($studio) { $studio.Sid } else { "" })
        venv = $venv; app = $app } | ConvertTo-Json)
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
        # never under a gate or a reseed (since v0.181.354 a lane session does not make the slot
        # busy): it takes the new settings or key at its next start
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
        $StoppedTasks.Remove("Foundry lanes client")
        Ok "the lanes account's client started (task 'Foundry lanes client')"
    }
    Ok "$LanesUser's client settings written; it starts at boot (task 'Foundry lanes client')$(if ($studio) { "; Rojo serves $gameCopy" })"

    # v0.181.354 (D62, A-M2): a Studio account this run no longer names (another account, the
    # same name made again, or none) keeps nothing given here: its client stops, its task
    # ("Foundry Studio client", made again below for the account named now) stops and goes, and
    # its grants go below the relay folder (/remove:g /T /L, after the link walk: it wrote there).
    # A failure stops the run; slot.json keeps the old account (studio_user_prev) until it is done
    if ($prevStudio -or $oldStudioSid) {
        $was = if ($prevStudio) { $prevStudio } else { $oldStudioSid }
        if ($oldStudioSid) { $null = Stop-SignInClientOf $venv $oldStudioSid }
        if (Get-ScheduledTask -TaskName "Foundry Studio client" -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName "Foundry Studio client" -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName "Foundry Studio client" -Confirm:$false -ErrorAction Stop
        }
        $oldRelay = Join-Path $slotDir "relay"
        if ($oldStudioSid -and (Test-Path -LiteralPath $oldRelay)) {
            Assert-NoReparse $oldRelay "the Studio account"
            & icacls $oldRelay /remove:g "*$oldStudioSid" /T /L /C /Q | Out-Null
            Test-Exit "icacls $oldRelay /remove:g (the previous Studio account $was)"
        }
        if ($oldStudioSid) {
            Ok "the previous Studio account ($was) has no access to the relay folder any more; its client and task are gone"
            # v0.181.354 (D62, A-M2): as for an earlier lanes account, the account itself is never
            # changed here: it stays enabled, and it may hold the earlier owner's Roblox sign-in.
            # Named by its SID's current name (never a name made again for another account)
            $oldName = Get-LocalAccountName $oldStudioSid
            if ($oldName) {
                $q = if ($oldName -match '\s') { "`"$oldName`"" } else { $oldName }
                Warn "the previous Studio account ($oldName) stays enabled and in Remote Desktop Users, and its profile may still hold the earlier owner's Roblox sign-in: disable it (net user $q /active:no) and take it out of Remote Desktop Users (net localgroup `"Remote Desktop Users`" $q /delete), or remove it"
            }
        } else {
            Warn "the previous Studio account ($was) could not be found (removed?): its task is gone; nothing else of it is named here"
        }
        $sj.Remove("studio_user_prev")
        $sj.Remove("studio_sid_prev")
        [IO.File]::WriteAllText($slotJson, ($sj | ConvertTo-Json), $Utf8)
    }

    $studioReady = $false
    if ($studio) {
        # ------------------------------------------------------------ 7b. the Studio account
        # v0.181.345 (D49 W2, D58/D59): Studio runs in $($studio.Name)'s desktop session; its
        # Foundry Client there runs Studio's MCP servers and its reopen for the gate (the relay)
        Say "7/8 the Studio account $($studio.Name) (D59)"
        $relayDir = Join-Path $slotDir "relay"
        New-Item -ItemType Directory -Force -Path $relayDir | Out-Null
        # v0.181.347 (D60): the lanes account reads the relay file (the gate's checkout and the
        # lanes' Studio MCP run as it); administrators too (the upkeep's doctor).
        # v0.181.351 (A-H1): the link check right before (the Studio account could have emptied
        # the folder and made it a junction to C:\Foundry\bin), /L on each icacls, and the Studio
        # account gets on the folder itself only list, read, add a file and add a folder (no
        # DELETE, no WRITE_DAC): Modify below it by inheritance only. What its client's relay
        # needs stays: a private folder of its own in it, the file made there and moved over
        # mcp-relay.json (that file carries its own permissions: the Studio account's full control)
        Assert-NoReparse $relayDir "the Studio account"
        & icacls $relayDir /inheritance:r /grant:r "*$($lanesAcct.Sid):(OI)(CI)RX" `
            "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L | Out-Null
        Test-Exit "icacls $relayDir"
        # v0.181.351 (review): never empty (a file the Studio account cannot remove)
        Set-KeepFile $relayDir
        Grant-AccountFolder $relayDir $studio.Sid "the Studio account"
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
        # v0.181.353 (D62): recorded without the place (account-setup takes the new owner's from
        # the settings the reseed pulled)
        Write-Private (Join-Path $setupDir "studio.json") ($sw | ConvertTo-Json -Depth 6)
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
                $StoppedTasks.Remove("Foundry Studio client")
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
        # v0.181.353 (D62): no Studio account to set up again after a change of user
        Remove-Item -LiteralPath (Join-Path $setupDir "studio.json") -Force -ErrorAction SilentlyContinue
        # a run before with -StudioUser: its task goes (the lanes account's client stays; its
        # Rojo stays set up: turn it off on its page if you like)
        if (Get-ScheduledTask -TaskName "Foundry Studio client" -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName "Foundry Studio client" -Confirm:$false -ErrorAction SilentlyContinue
            Ok "the Studio account's task removed"
        }
        Warn "no -StudioUser: this slot holds lanes but runs no Studio gate (D59: run this again with -StudioUser <the non-admin account that runs Studio>)"
    }
    # v0.181.354 (D62, A-L1): Foundry moved and the clients restarted: the slot lock goes
    Exit-SlotLock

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
    # v0.181.354 (D62, A-M1): the game mirrors too (it read them), and a failure stops the run
    # (icacls answers 0 when the account has no entry there): the message below is then true.
    # Users' read is gone from all of these (above), so its own entries were its only way in
    if ($oldLanesSid) {
        $mirrorsNow = @(Get-ChildItem -LiteralPath $slotDir -Directory -Filter "*.git" -Force | Where-Object { $_.Name -ine "foundry.git" } | ForEach-Object { $_.FullName })
        foreach ($x in @($lanes, $workDir, $stateDir, $rokitHome, $sec, $keyFile, $lanesKeyFile, (Join-Path $slotDir "relay")) + $mirrorsNow) {
            if (-not (Test-Path -LiteralPath $x)) { continue }
            # v0.181.351 (review): the recursive /remove:g walks folders other accounts write in:
            # no link and no file with another name there (else the run stops, naming it)
            if (Test-Path -LiteralPath $x -PathType Container) { Assert-NoReparse $x "another account" } else { Assert-OneName $x }
            & icacls $x /remove:g "*$oldLanesSid" /T /L /C /Q | Out-Null
            Test-Exit "icacls $x /remove:g (the previous lanes account $prevLanes)"
        }
    }
    if ($prevLanes) {
        $sj.Remove("lanes_user_prev")
        [IO.File]::WriteAllText($slotJson, ($sj | ConvertTo-Json), $Utf8)
        if ($oldLanesSid) {
            Ok "the previous lanes account ($prevLanes) has no access to the lane store, the game copies and mirrors, the marks, the Rokit home, the secrets or the keys any more (it reads, as every account, only what C:\Foundry runs)"
        } else {
            Warn "the previous lanes account ($prevLanes) could not be found (removed?): nothing of it is named here any more"
        }
        Warn "the previous lanes account ($prevLanes) no longer logs in over ssh (only this account and $LanesUser do), but it can still sign in on this PC: disable it (net user $prevLanes /active:no) or remove it"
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
    # v0.181.351: 9 = the lanes account is locked on the router (its message above): stop; 10 =
    # ready, but an admin switched the slot off and it stays off (the note above)
    if ($rc -eq 9) { Die "the router keeps this slot's lanes account: change it on Access -> Machines (an admin) first, then run this again" }
    if ($rc -eq 0) { Ok "the router switched $slot on" }
    elseif ($rc -eq 10) { Warn "$slot is ready but stays switched off (an admin switched it off): an admin switches it on again on the router" }
    else { Warn "could not report ready (exit $rc)" }
    $readyOk = ($rc -eq 0 -or $rc -eq 10)
    # v0.181.351 (item 2): the lanes account's own key. It pulls only (the router refuses it
    # everywhere but the secrets bundle: never /ready, host keys, the enrolment or the keys), so
    # the lanes account never holds anything that speaks for the slot. Asked for with the slot
    # key, after /ready (the router mints one only for a Windows slot with a lanes account);
    # each run mints a new one (the router revokes the one before). Written as the slot key is:
    # owner administrators, nothing inherited, administrators and SYSTEM full, the lanes account
    # read, never readable by Users
    $tmpLanesKey = Join-Path $work "lanes-key.txt"
    $rc = -1
    if ($readyOk) {
        $env:KEYFILE = $keyFile
        Invoke-Helper @("lanes-key", $tmpLanesKey) | ForEach-Object { if ($_) { Write-Host $_ } }
        $rc = $LASTEXITCODE
        Remove-Item Env:KEYFILE -ErrorAction SilentlyContinue
    }
    if ($rc -eq 0 -and (Test-Path -LiteralPath $tmpLanesKey)) {
        Write-Private $lanesKeyFile ([IO.File]::ReadAllText($tmpLanesKey).Trim()) $lanesAcct.Sid "R"
        Ok "a new lanes key for $LanesUser in $lanesKeyFile (it only pulls the slot's secrets)"
    } else {
        Warn "no new lanes key ($(if ($readyOk) { "exit $rc" } else { 'the router did not take ready' })): $LanesUser's pulls of the slot's secrets fail until it has one; run this again once the router answers"
    }
    Remove-Item -LiteralPath $tmpLanesKey -Force -ErrorAction SilentlyContinue
    Push-Location $app
    & $py -m foundry_client doctor --platform
    Test-Exit "doctor --platform" -Soft
    Pop-Location
    # v0.181.349 (D49 W4): the scripts' release, one line (foundry-slot status prints it as
    # "scripts: v<release>"; Fleet shows it, and when it is older than the coordinator).
    # v0.181.354 (fix A354-5): written here, last, right before the complete-run mark (step 5
    # removed the old one): only a run that went to the end names its release
    [IO.File]::WriteAllText($releaseFile, "$version`n", $Utf8)
    Ok "release $version in $releaseFile"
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
    Start-StoppedTasks
    # v0.181.354 (D62, A-L1): a stop between step 4 and the restarts lets the slot lock go too
    Exit-SlotLock
}
Write-Host "`nLeft for you: install Roblox Studio and sign in once (in the Studio account); on Access -> Machines, Lanes: on for $slot (the router set os = windows and studio = native when the slot was added as Windows)." -ForegroundColor White
# v0.181.351 (review): a slot upgraded from v0.181.347 to .350 kept a slot key the lanes account
# could read (this run removed that grant, not the key): a new code gives a new key, and the
# router revokes the old one
if ($slotKeyReaders.Count -gt 0) {
    $byLanes = ($slotKeyReaders -contains $lanesAcct.Sid) -or ($oldLanesSid -and ($slotKeyReaders -contains $oldLanesSid))
    $by = if ($byLanes) { "the lanes account" } else {
        "another account (" + (($slotKeyReaders | ForEach-Object { $r = [string]$_; try { (New-Object Security.Principal.SecurityIdentifier $r).Translate([Security.Principal.NTAccount]).Value } catch { $r } }) -join ", ") + ")"
    }
    Write-Host "`n!  make a new code on Access -> Machines and run this again: the old slot key was readable by $by" -ForegroundColor Yellow
}
# v0.181.355 (slot upgrade): a run that went to the end exits 0 (slot-upgrade.ps1 reads its exit
# code; a native tool's code left over, such as the doctor's, is not this run's)
exit 0
