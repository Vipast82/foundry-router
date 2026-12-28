# slot-upgrade.ps1 (v0.181.355, slot upgrade): a Windows slot upgrades itself to the router's
# release by running its own installer's repair (install\slot.ps1 -Repair -Unattended), as the
# slot's administrator, in a one-shot scheduled task (the installer restarts sshd and the
# clients, so it never runs in the coordinator's ssh session). The installer copies this file
# into C:\Foundry\bin with the other scripts; `foundry-slot upgrade` and `foundry-slot status`
# run it (the coordinator's upkeep, as the admin, over ssh).
#
#   slot-upgrade.ps1 -Root C:\Foundry -Check   (foundry-slot upgrade, before its lock and busy
#                                              check) "upgrade: FAIL not the administrator"
#                                              (exit 1) unelevated; "upgrade: running since
#                                              <iso>" when an upgrade runs; else "upgrade: may
#                                              start". Changes nothing
#   slot-upgrade.ps1 -Root C:\Foundry -Start   (foundry-slot upgrade, under the slot lock, when
#                                              idle) the same checks, then <Root>\studio-slot\
#                                              upgrade.json = {"state":"started","from":<bin\
#                                              .release or "">,"at":<iso utc>}, and the one-shot
#                                              task "Foundry slot upgrade" registered (the
#                                              current account, S4U, RunLevel Highest: Windows
#                                              PowerShell by its full path, -NoProfile
#                                              -ExecutionPolicy Bypass -File <Root>\bin\
#                                              slot-upgrade.ps1 -Root <Root>) and started;
#                                              "upgrade: started". A task that does not start:
#                                              the record says failed, "upgrade: FAIL ..."
#   slot-upgrade.ps1 -Root C:\Foundry -Status  (foundry-slot status) one line from upgrade.json:
#                                              "upgrade: <state> <at>[ rc <n>][ to v<release>]
#                                              [: <last line>]" (started, running, ok, failed),
#                                              "upgrade: none" without a record, "upgrade:
#                                              unknown (<why>)" for one that cannot be read
#   slot-upgrade.ps1 -Root C:\Foundry          (the task's run) reads <Root>\studio-slot\
#                                              slot.json (lanes_user, studio_user, router: the
#                                              installer checks them all again), writes state
#                                              running, runs -Installer (default <Root>\app\
#                                              install\slot.ps1) -Repair -Unattended -Root
#                                              <Root> -LanesUser <lanes> [-StudioUser <studio>]
#                                              with -Shell (default Windows PowerShell by its
#                                              full path), its output to <Root>\studio-slot\
#                                              upgrade.log (administrators and SYSTEM only, the
#                                              last run's only), then upgrade.json =
#                                              {"state":"ok"|"failed","from","to":<the new
#                                              bin\.release or "">,"at","rc","last":<the log's
#                                              last non-empty line, cut to 200>} and its task
#                                              unregistered. ok: the installer's exit 0 and its
#                                              release mark written
# A run that dies leaves "started" or "running": once that is 2 hours old and no task "Foundry
# slot upgrade" runs, it reads as failed ("stopped part way") in -Status, and -Check and -Start
# let a new upgrade start. v0.181.355 (fix round 2): a record still "started" 5 minutes on, with
# no task of ours Running or Queued, reads as "failed <at>: the task never ran (last result
# <LastTaskResult>)" ("(no task)" when there is none) the same way. upgrade.json and upgrade.log are written in an admin-only folder of
# the root and moved into place in one step (administrators and SYSTEM only, nothing inherited;
# a reader never finds the record missing between two writes).
# v0.181.355 (fix F1): a task by that name counts as this upgrade's only when it runs as this
# administrator (its SID), by S4U at the highest run level, and its one action is exactly
# Windows PowerShell by its full path with -NoProfile -ExecutionPolicy Bypass -File
# "<Root>\bin\slot-upgrade.ps1" -Root "<Root>". Any other (another account may make one in the
# task root) is no upgrade that runs; -Start removes it and registers a new task (never one
# updated in place), and notes it in the record and the run's log.
# v0.181.355 (fix F3): while an upgrade runs, the slot's busy marker <Root>\studio-slot\
# slot-busy.upgrade (until=, by=upgrade runs, owner=) makes every busy check say "upgrade runs"
# (foundry-slot's verbs, gates, reseeds, idle): -Start writes it, the task's run renews it every
# minute and removes it at its end. The installer's own idle check skips it: the run gives the
# installer its owner in FOUNDRY_SLOT_UPGRADE_MARK.
# Exit codes: 0 done (-Status always), 1 failed (the last line says why).
param(
    [string]$Root = "C:\Foundry",
    # the installer the task's run repairs with (tests: a stand-in script)
    [string]$Installer = "",
    # the PowerShell that runs it, and the task's program (tests: another one)
    [string]$Shell = "",
    [switch]$Check,
    [switch]$Start,
    [switch]$Status
)
$ErrorActionPreference = "Stop"
# v0.181.355 (fix round 2): no progress records (a cmdlet's progress on the console would come
# before or between the answer's lines)
$ProgressPreference = "SilentlyContinue"
function Out([string]$t) { [Console]::Out.WriteLine($t) }
function Fail([string]$t) { Out "upgrade: FAIL $t"; exit 1 }

# ------------------------------------------------------------------ functions (v0.181.355)
# The ones that touch the system (elevation, ACLs, the task) are small and named, so the tests
# replace them (or the cmdlets they call) with stand-ins.
$TaskName = "Foundry slot upgrade"
$StaleSeconds = 7200                    # a run "running" this long, no task: failed
# v0.181.355 (fix round 2): a record still "started" this long with no task of ours Running or
# Queued: the task never ran (S4U refused by policy, -Start ended between the record and the
# registration), read as failed; it no longer holds reseeds, lane-keys and moves for 2 hours
$NeverRanSeconds = 300
$Utf8 = New-Object Text.UTF8Encoding $false
$Inv = [Globalization.CultureInfo]::InvariantCulture
$AtFormat = "yyyy-MM-dd'T'HH:mm:ss'Z'"
# fix F3: the busy marker lasts 10 minutes past its last renewal (every minute while the run
# waits for the installer; FOUNDRY_UPGRADE_MARK_BEAT in seconds, tests); -Start's lasts 7 (the
# task may take a moment to start; a task that never ran reads as failed after 5, check of the
# fixes)
$MarkSeconds = 600
$MarkStartSeconds = 420
$MarkBeat = 60
if ($env:FOUNDRY_UPGRADE_MARK_BEAT -cmatch '^[1-9][0-9]{0,3}\z') { $MarkBeat = [int]$env:FOUNDRY_UPGRADE_MARK_BEAT }
$MarkOwner = ""

function Test-Elevated {
    $me = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}
function Get-CurrentUser { return [Security.Principal.WindowsIdentity]::GetCurrent().Name }
function Get-CurrentSid { return [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
function Resolve-Sid([string]$Name) {
    # an account name (or a SID) as a SID, "" when it names no account
    if ($Name -cmatch '^S-1-[0-9-]+\z') { return $Name }
    try { return (New-Object Security.Principal.NTAccount $Name).Translate([Security.Principal.SecurityIdentifier]).Value } catch { return "" }
}
function Get-UpgradeTasks {
    # every task by this name in the task root (ours or not)
    $t = Get-ScheduledTask -TaskPath "\" -TaskName $TaskName -ErrorAction SilentlyContinue
    return @($t | Where-Object { $null -ne $_ })
}
function Get-TaskArguments {
    return "-NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $binDir 'slot-upgrade.ps1')`" -Root `"$Root`""
}
function Test-OurTask($T) {
    # fix F1: ours only when it runs as this administrator (its SID), by S4U at the highest run
    # level, and its one action is exactly Windows PowerShell (by its full path) running this
    # slot's slot-upgrade.ps1 with the arguments -Start gives it. A standard account may make a
    # task by this name in the task root: it is never taken for an upgrade that runs
    try {
        $p = $T.Principal
        if (-not $p) { return $false }
        $sid = Resolve-Sid ([string]$p.UserId)
        if (-not $sid -or $sid -ne (Get-CurrentSid)) { return $false }
        if ([string]$p.LogonType -ne "S4U" -or [string]$p.RunLevel -ne "Highest") { return $false }
        $acts = @($T.Actions)
        if ($acts.Count -ne 1) { return $false }
        if (([string]$acts[0].Execute).Trim('"') -ne $Shell) { return $false }
        return ([string]$acts[0].Arguments -ceq (Get-TaskArguments))
    } catch { return $false }
}
function Test-ForeignTask {
    foreach ($t in @(Get-UpgradeTasks)) { if (-not (Test-OurTask $t)) { return $true } }
    return $false
}
function Get-UpgradeTaskState {
    # our task's state (Ready, Running, Queued, ...), "" when there is none (fix F1: a task by
    # this name that is not ours is no upgrade that runs)
    foreach ($t in @(Get-UpgradeTasks)) { if (Test-OurTask $t) { return [string]$t.State } }
    return ""
}
function Get-UpgradeTaskResult {
    # fix round 2: our task's last result (LastTaskResult), "" when there is no task of ours
    foreach ($t in @(Get-UpgradeTasks)) {
        if (Test-OurTask $t) {
            try {
                $i = Get-ScheduledTaskInfo -TaskPath "\" -TaskName $TaskName -ErrorAction Stop
                return [string][int64]$i.LastTaskResult
            } catch { return "unknown" }
        }
    }
    return ""
}
function Get-NeverRanText {
    $r = Get-UpgradeTaskResult
    if (-not $r) { return "the task never ran (no task)" }
    return "the task never ran (last result $r)"
}
function Get-RunLimit($Rec) {
    # how long a "started" or "running" record counts as an upgrade that runs with no task of
    # ours Running or Queued (fix round 2: "started" only for the grace)
    if ($Rec.state -eq "started") { return $NeverRanSeconds }
    return $StaleSeconds
}
function Register-UpgradeTask([string]$Exe, [string]$Arguments, [string]$Dir, [string]$User) {
    # one-shot (no trigger): started here, unregistered by its own run at the end. Never with
    # -Force (fix F1): a task by this name that is there now is not updated in place keeping its
    # security; -Start removed every one first, so one made since then fails the start
    $act = New-ScheduledTaskAction -Execute $Exe -Argument $Arguments -WorkingDirectory $Dir
    $prin = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Highest
    $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 3) -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskPath "\" -TaskName $TaskName -Action $act -Principal $prin -Settings $set | Out-Null
    Start-ScheduledTask -TaskPath "\" -TaskName $TaskName | Out-Null
}
function Remove-UpgradeTask {
    # every task by this name in the task root (ours, or one another account made)
    try { Unregister-ScheduledTask -TaskPath "\" -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null } catch { }
}
function Move-Replace([string]$From, [string]$To) {
    # fix F8: a file moved over another in one step (MoveFileEx, replace existing, on one disk):
    # a reader finds the old file or the new one, never none, and the file keeps its own
    # permissions (File.Replace would give it the old file's)
    if (-not ("FoundrySlotUpgrade.Move" -as [type])) {
        Add-Type -TypeDefinition @"
#pragma warning disable 169, 414, 649
#pragma warning disable
using System.Runtime.InteropServices;
namespace FoundrySlotUpgrade {
    public static class Move {
        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        public static extern bool MoveFileExW(string from, string to, int flags);
    }
}
"@
    }
    # MOVEFILE_REPLACE_EXISTING (1) | MOVEFILE_WRITE_THROUGH (8)
    if (-not [FoundrySlotUpgrade.Move]::MoveFileExW($From, $To, 9)) {
        throw "could not move $From to $To (Windows error $([Runtime.InteropServices.Marshal]::GetLastWin32Error()))"
    }
}
function Get-Epoch { return [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
function Write-BusyMark([int]$For) {
    # fix F3: the slot's busy marker, as a gate's (until=, by=, owner=): written beside it and
    # moved over it in one step, readable as its folder lets (gates and the lanes account read
    # busy markers). Never through a link
    foreach ($x in $slotDir, $markFile) {
        if ((Test-Path -LiteralPath $x) -and (Test-Link $x)) { throw "$x is a link (junction or symbolic link)" }
    }
    $tmp = Join-Path $slotDir (".slot-busy.upgrade." + [guid]::NewGuid().ToString("N"))
    [IO.File]::WriteAllText($tmp, "until=$((Get-Epoch) + $For)`nby=upgrade runs`nowner=$MarkOwner`n", $Utf8)
    try { Move-Replace $tmp $markFile } catch { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue; throw }
}
function Remove-BusyMark {
    try {
        if ((Test-Path -LiteralPath $markFile) -and -not (Test-Link $markFile)) { Remove-Item -LiteralPath $markFile -Force }
    } catch { }
}
function Invoke-Native([string]$Exe, [string[]]$A) {
    # a native tool's error text never ends the script (Windows PowerShell 5.1 turns redirected
    # stderr into errors); its exit code is returned
    $eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { & $Exe @A 2>&1 | Out-Null; $rc = $LASTEXITCODE } catch { $rc = 1 } finally { $ErrorActionPreference = $eap }
    $global:LASTEXITCODE = 0
    return $rc
}
function Invoke-Icacls([string[]]$A) {
    $rc = Invoke-Native "icacls.exe" $A
    if ($rc -ne 0) { throw "icacls $($A[0]) $($A[1]) exited $rc" }
}
function Test-Link([string]$Path) {
    try { return ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) -ne 0 } catch { return $false }
}
function Get-Now { return [DateTime]::UtcNow.ToString($AtFormat, $Inv) }
function Get-OneLine([string]$t, [int]$Max = 200) {
    # control characters as spaces (a CR, a vertical tab, NEL or a Unicode line or paragraph
    # separator in it would fake a line of status for some reader), cut
    $s = ([regex]::Replace([string]$t, '[\x00-\x1f\x7f-\x9f\u2028\u2029]', ' ')).Trim()
    if ($s.Length -gt $Max) { $s = $s.Substring(0, $Max) }
    return $s
}
function Get-AtText($v) {
    # an ISO time (UTC, seconds, Z) from the record; PowerShell 7's ConvertFrom-Json gives one as
    # a DateTime. "" when it is neither
    if ($v -is [DateTime]) { return $v.ToUniversalTime().ToString($AtFormat, $Inv) }
    if ($v -is [string] -and $v -cmatch '^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\z') { return $v }
    return ""
}
function Get-AgeSeconds([string]$At) {
    $t = [DateTime]::ParseExact($At, $AtFormat, $Inv,
        [Globalization.DateTimeStyles]::AssumeUniversal -bor [Globalization.DateTimeStyles]::AdjustToUniversal)
    return ([DateTime]::UtcNow - $t).TotalSeconds
}
function Read-Release {
    # the slot's scripts' release (the installer writes bin\.release at the end of a complete
    # run), "" when there is none or it is not a release number
    $f = Join-Path $binDir ".release"
    try {
        if (-not (Test-Path -LiteralPath $f -PathType Leaf) -or (Test-Link $f)) { return "" }
        $l = @([IO.File]::ReadAllLines($f, $Utf8))
        if ($l.Count -eq 0) { return "" }
        $v = $l[0].Trim()
        if ($v -cmatch '^\d+\.\d+\.\d+\z') { return $v }
    } catch { }
    return ""
}
function Read-Record {
    # upgrade.json as a hashtable of checked values; $null when there is none; @{ Bad = <why> }
    # when it cannot be read
    if (-not (Test-Path -LiteralPath $recordFile)) { return $null }
    if (Test-Link $recordFile) { return @{ Bad = "upgrade.json is a link" } }
    try { $j = [IO.File]::ReadAllText($recordFile, $Utf8) | ConvertFrom-Json } catch { return @{ Bad = "upgrade.json cannot be read" } }
    if ($j -isnot [System.Management.Automation.PSCustomObject]) { return @{ Bad = "upgrade.json is not a JSON object" } }
    $out = @{ state = ""; at = ""; from = ""; to = ""; rc = $null; last = ""; note = "" }
    $s = $j.PSObject.Properties["state"]
    if (-not $s -or $s.Value -isnot [string] -or @("started", "running", "ok", "failed") -cnotcontains $s.Value) {
        return @{ Bad = "upgrade.json names no state" }
    }
    $out.state = $s.Value
    $a = $j.PSObject.Properties["at"]
    if ($a) { $out.at = Get-AtText $a.Value }
    if (-not $out.at) { return @{ Bad = "upgrade.json names no time" } }
    foreach ($k in "from", "to") {
        $p = $j.PSObject.Properties[$k]
        if ($p -and $p.Value -is [string] -and $p.Value -cmatch '^\d+\.\d+\.\d+\z') { $out[$k] = $p.Value }
    }
    $p = $j.PSObject.Properties["rc"]
    if ($p -and ($p.Value -is [int] -or $p.Value -is [long])) { $out.rc = [int64]$p.Value }
    $p = $j.PSObject.Properties["last"]
    if ($p -and $p.Value -is [string]) { $out.last = Get-OneLine $p.Value }
    # fix F1: -Start's note (a task another account made was removed), for the run's log
    $p = $j.PSObject.Properties["note"]
    if ($p -and $p.Value -is [string]) { $out.note = Get-OneLine $p.Value }
    return $out
}
function Write-Private([string]$Path, [string]$Text) {
    # account-setup.ps1's Write-Private: the file is made in a new folder of the root that only
    # administrators and SYSTEM may open, gets its own permissions there (owner administrators,
    # nothing inherited, administrators and SYSTEM full), then moves into place over the old one
    # in one step (fix F8; a move on one disk keeps them). A link at the path or as its folder is
    # refused
    $dir = Split-Path -Parent $Path
    foreach ($x in $dir, $Path) {
        if ((Test-Path -LiteralPath $x) -and (Test-Link $x)) { throw "$x is a link (junction or symbolic link)" }
    }
    $stage = Join-Path $Root (".new-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $stage -ErrorAction Stop | Out-Null
    try {
        Invoke-Icacls @($stage, "/inheritance:r", "/grant:r", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F", "/L")
        $tmp = Join-Path $stage (Split-Path -Leaf $Path)
        $fs = New-Object IO.FileStream($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $b = $Utf8.GetBytes($Text); $fs.Write($b, 0, $b.Length) } finally { $fs.Dispose() }
        Invoke-Icacls @($tmp, "/setowner", "*S-1-5-32-544", "/L")
        Invoke-Icacls @($tmp, "/inheritance:r", "/grant:r", "*S-1-5-32-544:(F)", "*S-1-5-18:(F)", "/L")
        foreach ($x in $dir, $Path) {
            if ((Test-Path -LiteralPath $x) -and (Test-Link $x)) { throw "$x is a link (junction or symbolic link)" }
        }
        Move-Replace $tmp $Path
    } finally {
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
}
function Write-Record($Rec) {
    # one JSON object on one line (an ordered dictionary: the keys in the contract's order)
    Write-Private $recordFile (($Rec | ConvertTo-Json -Compress) + "`n")
}
function Get-StatusLine {
    $r = Read-Record
    if ($null -eq $r) { return "upgrade: none" }
    if ($r.Bad) { return "upgrade: unknown ($($r.Bad))" }
    if (($r.state -eq "started" -or $r.state -eq "running") -and (Get-AgeSeconds $r.at) -ge (Get-RunLimit $r)) {
        $ts = Get-UpgradeTaskState
        if ($ts -ne "Running" -and $ts -ne "Queued") {
            # fix round 2: still "started" after the grace: its task never ran
            if ($r.state -eq "started") { return "upgrade: failed $($r.at): $(Get-NeverRanText)" }
            return "upgrade: failed $($r.at): stopped part way"
        }
    }
    $line = "upgrade: $($r.state) $($r.at)"
    if ($null -ne $r.rc) { $line += " rc $($r.rc)" }
    if ($r.to) { $line += " to v$($r.to)" }
    if ($r.last) { $line += ": $($r.last)" }
    return $line
}
function Get-RunningSince {
    # since when an upgrade runs ("" when none does): its task running, or a record "running"
    # younger than 2 hours (the installer may outlive a lost task state) or "started" younger
    # than 5 minutes (the task may be between its start and its first line; fix round 2: later,
    # with no task of ours Running or Queued, it never ran)
    $ts = Get-UpgradeTaskState
    $r = Read-Record
    $active = ($null -ne $r) -and -not $r.Bad -and ($r.state -eq "started" -or $r.state -eq "running")
    if ($ts -eq "Running" -or $ts -eq "Queued") {
        if ($active) { return $r.at }
        return (Get-Now)
    }
    if ($active -and (Get-AgeSeconds $r.at) -lt (Get-RunLimit $r)) { return $r.at }
    return ""
}
function Start-Upgrade {
    $script = Join-Path $binDir "slot-upgrade.ps1"
    if ((Test-Link $binDir) -or (Test-Link $script)) { Fail "$script is a link (junction or symbolic link): run install\slot.ps1 -Repair by hand" }
    if (-not (Test-Path -LiteralPath $script -PathType Leaf)) { Fail "no $script (the slot's scripts are older than this one): run install\slot.ps1 -Repair by hand" }
    if (-not (Test-Path -LiteralPath $Shell -PathType Leaf)) { Fail "no Windows PowerShell at $Shell" }
    $from = Read-Release
    # fix F1: a task by this name that is not ours (another account made it) is noted, and
    # removed below with any of ours that is not running (a run that died)
    $note = ""
    if (Test-ForeignTask) { $note = "a task '$TaskName' not made by the administrator was removed" }
    $rec = [ordered]@{ state = "started"; from = $from; at = (Get-Now) }
    if ($note) { $rec.note = $note }
    try {
        Write-Record $rec
    } catch { Fail "$recordFile could not be written ($(Get-OneLine $_.Exception.Message))" }
    # fix F3: the slot is busy from now on (its run renews the marker and removes it at its end)
    $script:MarkOwner = "start-" + [guid]::NewGuid().ToString("N")
    try {
        Write-BusyMark $MarkStartSeconds
    } catch {
        $why = "the busy marker $markFile could not be written ($(Get-OneLine $_.Exception.Message 160))"
        try { Write-Record ([ordered]@{ state = "failed"; from = $from; to = ""; at = (Get-Now); rc = -1; last = $why }) } catch { }
        Fail $why
    }
    try {
        # a new task, never one updated in place (fix F1)
        Remove-UpgradeTask
        Register-UpgradeTask $Shell (Get-TaskArguments) $Root (Get-CurrentUser)
    } catch {
        $why = "the task '$TaskName' did not start ($(Get-OneLine $_.Exception.Message 160))"
        Remove-UpgradeTask
        Remove-BusyMark
        try { Write-Record ([ordered]@{ state = "failed"; from = $from; to = ""; at = (Get-Now); rc = -1; last = $why }) } catch { }
        Fail $why
    }
    if ($note) { Out "upgrade: note: $note" }
    Out "upgrade: started"
}
function Read-SlotAccounts {
    # the installer's slot.json: the accounts it set up (the installer checks every value again)
    $f = Join-Path $slotDir "slot.json"
    if (-not (Test-Path -LiteralPath $f -PathType Leaf)) { throw "no $f (the installer's record): run install\slot.ps1 -Repair by hand" }
    if (Test-Link $f) { throw "$f is a link (junction or symbolic link): run install\slot.ps1 -Repair by hand" }
    try { $j = [IO.File]::ReadAllText($f, $Utf8).Trim([char]0xFEFF, " ", "`t", "`r", "`n") | ConvertFrom-Json } catch { $j = $null }
    if ($j -isnot [System.Management.Automation.PSCustomObject]) { throw "$f cannot be read (not a JSON object): run install\slot.ps1 -Repair by hand" }
    $acct = '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}\z'
    $l = $j.PSObject.Properties["lanes_user"]
    if (-not $l -or $l.Value -isnot [string] -or $l.Value -cnotmatch $acct) { throw "$f names no lanes account (lanes_user): run install\slot.ps1 -Repair -LanesUser <account> by hand" }
    $s = $j.PSObject.Properties["studio_user"]
    $studio = ""
    if ($s -and $s.Value -is [string] -and $s.Value -ne "") {
        if ($s.Value -cnotmatch $acct) { throw "$f's studio_user is not an account name: run install\slot.ps1 -Repair by hand" }
        $studio = $s.Value
    }
    $r = $j.PSObject.Properties["router"]
    if (-not $r -or $r.Value -isnot [string] -or $r.Value -cnotmatch '^https?://([A-Za-z0-9][A-Za-z0-9.-]{0,252}|\[[0-9A-Fa-f:.]{2,45}\])(:\d{1,5})?/?\z') {
        throw "$f names no router address: run install\slot.ps1 -Repair -Router <address> by hand"
    }
    return @{ Lanes = $l.Value; Studio = $studio }
}
function Get-LastLine([string[]]$Lines) {
    for ($i = $Lines.Count - 1; $i -ge 0; $i--) {
        $s = Get-OneLine $Lines[$i]
        if ($s) { return $s }
    }
    return ""
}
function Invoke-Installer([hashtable]$Acct, [string]$Note = "") {
    # the installer's repair, its output in an admin-only run folder (nothing inherited), then
    # the log (-Start's note first, stdout, then stderr) moved to upgrade.log; @{ Rc; Last }
    if ((Test-Link $Installer) -or -not (Test-Path -LiteralPath $Installer -PathType Leaf)) {
        throw "no installer at $($Installer): run install\slot.ps1 -Repair by hand"
    }
    if (-not (Test-Path -LiteralPath $Shell -PathType Leaf)) { throw "no Windows PowerShell at $Shell" }
    if (Test-Path -LiteralPath $runDir) {
        if (Test-Link $runDir) { throw "$runDir is a link (junction or symbolic link)" }
        Remove-Item -LiteralPath $runDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $runDir -ErrorAction Stop | Out-Null
    Invoke-Icacls @($runDir, "/inheritance:r", "/grant:r", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F", "/L")
    # the last run's log only: an older one goes now (a run that dies leaves its output in the
    # run folder)
    if (Test-Path -LiteralPath $logFile) {
        if (Test-Link $logFile) { throw "$logFile is a link (junction or symbolic link)" }
        Remove-Item -LiteralPath $logFile -Force
    }
    $out = Join-Path $runDir "out.log"
    $err = Join-Path $runDir "err.log"
    $in = Join-Path $runDir "stdin.txt"
    [IO.File]::WriteAllText($in, "", $Utf8)
    $a = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$Installer`" -Repair -Unattended -Root `"$Root`" -LanesUser $($Acct.Lanes)"
    if ($Acct.Studio) { $a += " -StudioUser $($Acct.Studio)" }
    # fix F3: the installer's own idle check skips this run's busy marker (its owner)
    $env:FOUNDRY_SLOT_UPGRADE_MARK = $MarkOwner
    # fix F10: never -Wait (Windows PowerShell 5.1 waits there for every process the installer
    # started, such as the clients it restarts): the installer itself, its handle kept so its
    # exit code can be read; the busy marker renewed while it runs
    $p = Start-Process -FilePath $Shell -ArgumentList $a -WorkingDirectory $runDir -NoNewWindow -PassThru `
        -RedirectStandardOutput $out -RedirectStandardError $err -RedirectStandardInput $in
    $null = $p.Handle
    while (-not $p.WaitForExit($MarkBeat * 1000)) {
        try { Write-BusyMark $MarkSeconds } catch { }
    }
    $p.WaitForExit()
    $rc = $p.ExitCode
    if ($null -eq $rc) { $rc = -1 }
    $o = @(); $e = @()
    if (Test-Path -LiteralPath $out) { $o = @([IO.File]::ReadAllLines($out)) }
    if (Test-Path -LiteralPath $err) { $e = @([IO.File]::ReadAllLines($err)) }
    $last = Get-LastLine $o
    if (-not $last) { $last = Get-LastLine $e }
    $text = ""
    if ($Note) { $text = "slot-upgrade: $Note before this run`n" }
    $text += ($o -join "`n") + "`n"
    if ((Get-LastLine $e)) { $text += "--- stderr ---`n" + ($e -join "`n") + "`n" }
    Write-Private $logFile $text
    Remove-Item -LiteralPath $runDir -Recurse -Force -ErrorAction SilentlyContinue
    return @{ Rc = [int64]$rc; Last = $last }
}
function Invoke-UpgradeRun {
    $from = ""
    $note = ""
    $old = Read-Record
    if ($null -ne $old -and -not $old.Bad) { $from = $old.from; $note = $old.note }
    if (-not $from) { $from = Read-Release }
    $ok = $false
    try {
        try {
            if (-not (Test-Elevated)) { throw "not elevated (the task runs as the administrator, RunLevel Highest)" }
            # fix F3: this run's own busy marker (its owner goes to the installer's idle check)
            $script:MarkOwner = "run-" + [guid]::NewGuid().ToString("N")
            try { Write-BusyMark $MarkSeconds } catch { throw "the busy marker $markFile could not be written ($($_.Exception.Message))" }
            $acct = Read-SlotAccounts
            Write-Record ([ordered]@{ state = "running"; from = $from; at = (Get-Now) })
            $res = Invoke-Installer $acct $note
            $to = Read-Release
            $last = $res.Last
            if ($res.Rc -eq 0 -and $to) { $ok = $true }
            elseif ($res.Rc -eq 0) { $last = "the installer ended (exit 0) without its release mark ($binDir\.release)" }
            $state = "failed"
            if ($ok) { $state = "ok" }
            Write-Record ([ordered]@{ state = $state; from = $from; to = $to; at = (Get-Now); rc = $res.Rc; last = $last })
        } catch {
            $ok = $false
            $why = Get-OneLine ("slot-upgrade: " + $_.Exception.Message)
            try { Write-Record ([ordered]@{ state = "failed"; from = $from; to = (Read-Release); at = (Get-Now); rc = -1; last = $why }) } catch { }
            Out $why
        }
    } finally {
        Remove-UpgradeTask
        Remove-BusyMark
    }
    if ($ok) { exit 0 }
    exit 1
}

# ------------------------------------------------------------------ the main flow
if (@(@($Check.IsPresent, $Start.IsPresent, $Status.IsPresent) | Where-Object { $_ }).Count -gt 1) { Fail "say one of -Check, -Start or -Status" }
try { $Root = [IO.Path]::GetFullPath($Root).TrimEnd('\') } catch { $Root = "" }
if ($Status -and -not $Root) { Out "upgrade: unknown (-Root is not a path)"; exit 0 }
if (-not $Root) { Fail "-Root is not a path" }
$slotDir = Join-Path $Root "studio-slot"
$binDir = Join-Path $Root "bin"
$recordFile = Join-Path $slotDir "upgrade.json"
$logFile = Join-Path $slotDir "upgrade.log"
$runDir = Join-Path $slotDir "upgrade-run"
$markFile = Join-Path $slotDir "slot-busy.upgrade"
if (-not $Installer) { $Installer = Join-Path $Root "app\install\slot.ps1" }
if (-not $Shell) { $Shell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe" }

if ($Status) {
    try { Out (Get-StatusLine) } catch { Out "upgrade: unknown ($(Get-OneLine $_.Exception.Message 160))" }
    exit 0
}
if ($Check -or $Start) {
    if (-not (Test-Elevated)) { Fail "not the administrator" }
    $since = ""
    try { $since = Get-RunningSince } catch { Fail "the upgrade's state cannot be read ($(Get-OneLine $_.Exception.Message 160))" }
    if ($since) { Out "upgrade: running since $since"; exit 0 }
    if ($Check) { Out "upgrade: may start"; exit 0 }
    Start-Upgrade
    exit 0
}
Invoke-UpgradeRun
