# studio-reset.ps1 (v0.181.348, Roblox game factory plan D61): reset a Windows slot's Studio
# account when the slot changes users. Run by `foundry-slot reseed --signout` as the slot's
# administrator (the coordinator's ssh account, elevated), never by hand with a password typed
# on a command line: the new password is the first line of standard input (the coordinator made
# it and stored it in the router's secret store first; it is never printed here).
#
#   1. the Studio account and the lanes account are disabled (no sign-in, no ssh, nothing of
#      theirs running while the rest runs: neither can swap a folder for a link under what this
#      elevated script removes), their sessions logged off and every process of theirs ended;
#   2. the Studio account's password is set to the new one (its old Credential Manager entries
#      become unreadable) and set never to expire; "studio password: set for <account>" tells
#      the coordinator so;
#   3. Roblox's sign-in and AutoSave files in its profile are removed (AppData\Local\Roblox\
#      LocalStorage, AppData\Local\Roblox\RobloxStudio\AutoSaves, Documents\ROBLOX\AutoSaves);
#   4. the old owner's lane stores (C:\Foundry\lanes\*), game copies (studio-slot\work\*) and
#      game mirrors (studio-slot\<Game>.git, not foundry.git) leave the slot (the reseed makes
#      the new game's mirror again, its first checkout the copy);
#   5. the lane store and the game copies' folder are locked against the Studio account (a deny
#      read entry, inherited);
#   6. both accounts are enabled again (only one this reset disabled: an account an admin had
#      disabled stays so) and the lanes account's client is started again.
# Removals never follow a link: a link is removed as a link, a link on the way into the
# Studio account's profile stops the reset, and a file or folder closed to administrators is
# taken back first (icacls /setowner /L), unless it is a file with another name (a hard link,
# v0.181.351: never taken back, its attributes never changed; the reset stops naming it if that
# name does not go as it is). What this reset disabled is marked in
# HKLM\SOFTWARE\Foundry\StudioReset (administrators only), so a retry enables it again. A
# failure after step 1 stops there and leaves both accounts disabled (nobody signs in to a
# half-reset account); the coordinator's next try runs it all again with a new password. A
# failure before it changes nothing. One reset runs at a time (a lock file in
# C:\Foundry\.studio-reset, which only administrators and SYSTEM may open anything in; a later one waits for an earlier one, so the
# password staged last is the one set last). -StudioOnly: the same owner's sign-in reset again,
# the Studio account only (no lanes account, lane store or game copy is touched). To give a
# slot left half-reset back (both accounts disabled, the reseed dropped): as its administrator,
# Enable-LocalUser for each account named in HKLM\SOFTWARE\Foundry\StudioReset (by SID), then
# remove that key; or run the reset again through the coordinator.
# Exit codes: 0 done, 1 failed (the last line says why).
param(
    [Parameter(Mandatory = $true)][string]$Account,
    [Parameter(Mandatory = $true)][string]$LanesUser,
    [string]$Root = "C:\Foundry",
    # the same owner's sign-in reset again (Studio found signed in to another Roblox account):
    # steps 1-3, 5 and 6 for the Studio account only; the lanes account, its lane stores and the
    # game copies are the owner's and stay (they are running the owner's lanes)
    [switch]$StudioOnly
)
$ErrorActionPreference = "Stop"
function Say([string]$t) { [Console]::Out.WriteLine("studio-reset: $t") }
function Fail([string]$t) { [Console]::Out.WriteLine("studio-reset: FAIL $t"); exit 1 }

# v0.181.351 (B-08): how many names (hard links) a file has, read on a handle that asks only to
# read its attributes (no sharing check) and never follows a link (FILE_FLAG_OPEN_REPARSE_POINT);
# -1 when it cannot be read. This elevated reset never changes the owner, the ACL or the
# attributes of a file with more than one name (or an unknown count): another of its names could
# be a system file's, and what it changes is that file. Such a name is removed only when it goes
# without that; else the reset stops, naming it.
try {
    if (-not ('FoundryResetLinks' -as [type])) {
        Add-Type -TypeDefinition @'
#pragma warning disable 169, 414, 649
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class FoundryResetLinks {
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
} catch { Fail "cannot read how many names a file has here ($($_.Exception.Message))" }
function Get-LinkCount([string]$p) { try { return [FoundryResetLinks]::Count($p) } catch { return -1 } }
function Test-OneName([string]$p) {
    # a folder (or a link to one) has one name; a file: its count read, never through a link
    try { $a = [IO.File]::GetAttributes($p) } catch { return $false }
    if ($a -band [IO.FileAttributes]::Directory) { return $true }
    return (Get-LinkCount $p) -eq 1
}
function Get-NamesText([string]$p) {
    $n = Get-LinkCount $p
    $s = if ($p.StartsWith("\\?\")) { $p.Substring(4) } else { $p }
    if ($n -lt 0) { return "$s (how many names it has could not be read)" }
    return "$s has $n names (hard links): its other names could be another file's"
}

# the new password: one line on standard input, never an argument
$pw = [Console]::In.ReadLine()
if (-not $pw -or $pw -notmatch '^[A-Za-z0-9-]{16,64}$') { Fail "no new password on standard input" }

$me = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not ([Security.Principal.WindowsPrincipal]$me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail "run it as the slot's administrator, elevated"
}
# one reset at a time: a try whose ssh ended may still run; this one waits for it (up to 10
# minutes), so the password set last is this one's, the one the router staged last. The lock is
# a file held open without sharing until this process ends, in a folder of the Foundry root
# that only administrators and SYSTEM may open anything in (its permissions set here on every
# run, nothing inherited: no other account can hold the file open to block a reset)
$lockDir = Join-Path ($Root.Replace('/', '\').TrimEnd('\')) ".studio-reset"
$ld = New-Object IO.DirectoryInfo $lockDir
if ($ld.Exists -and ($ld.Attributes -band [IO.FileAttributes]::ReparsePoint)) { Fail "$lockDir is a link: remove it" }
if (-not $ld.Exists) {
    try { $null = New-Item -ItemType Directory -Path $lockDir -ErrorAction Stop }
    catch { Fail "cannot make the reset lock's folder $lockDir ($($_.Exception.Message))" }
}
$lockPath = Join-Path $lockDir "reset.lock"
# what is in the folder takes on its new permissions with it (v0.181.351, B-08): only plain
# files with one name (the lock file), never a link, a folder or a file with another name
try { $inLock = @((New-Object IO.DirectoryInfo $lockDir).GetFileSystemInfos()) }
catch { Fail "cannot read $lockDir ($($_.Exception.Message)): give it back to administrators by hand" }
foreach ($c in $inLock) {
    if (($c.Attributes -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Directory)) -or
        -not (Test-OneName $c.FullName)) {
        Fail "$($c.FullName) is a link or a folder, has another name (a hard link) or cannot be read: remove it by hand"
    }
}
$eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
& icacls.exe $lockDir /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L /C /Q 2>&1 | Out-Null
$aclRc = $LASTEXITCODE; $ErrorActionPreference = $eap; $global:LASTEXITCODE = 0
if ($aclRc -ne 0) { Fail "could not close $lockDir to other accounts (icacls exited $aclRc)" }
$lockFile = $null
$until = (Get-Date).AddMinutes(10)
while (-not $lockFile) {
    try { $lockFile = [IO.File]::Open($lockPath, "OpenOrCreate", "ReadWrite", "None") }
    catch [System.IO.DirectoryNotFoundException] { Fail "cannot take the reset lock $lockPath (no folder)" }
    catch [System.IO.FileNotFoundException] { Fail "cannot take the reset lock $lockPath (not found)" }
    catch [System.IO.IOException] {
        if ((Get-Date) -gt $until) { Fail "an earlier reset still runs on this slot after 10 minutes: the next try waits for it again" }
        Start-Sleep -Seconds 5
    }
    catch { Fail "cannot take the reset lock $lockPath ($($_.Exception.Message))" }
}

foreach ($n in $Account, $LanesUser) {
    if ($n -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$') { Fail "'$n' is not a local account name" }
}
if ($Account -ieq $LanesUser) { Fail "the Studio account $Account is the lanes account" }
$Root = $Root.Replace('/', '\').TrimEnd('\')
$u = Get-LocalUser -Name $Account -ErrorAction SilentlyContinue
if (-not $u) { Fail "there is no local account $Account" }
$sid = $u.SID.Value
if ($sid -eq $me.User.Value) { Fail "$Account is the account running this" }
$lu = Get-LocalUser -Name $LanesUser -ErrorAction SilentlyContinue
if (-not $lu) { Fail "there is no local account $LanesUser (the lanes account)" }
$lsid = $lu.SID.Value
if ($lsid -eq $sid) { Fail "the Studio account $Account is the lanes account" }
if ($lsid -eq $me.User.Value) { Fail "the lanes account $LanesUser is the account running this" }
# the members' SIDs (Get-LocalGroupMember fails on a group holding an orphaned SID: then ADSI)
$admins = $null
try { $admins = @(Get-LocalGroupMember -SID "S-1-5-32-544" -ErrorAction Stop | ForEach-Object { $_.SID.Value }) } catch {
    try {
        $gname = (New-Object Security.Principal.SecurityIdentifier "S-1-5-32-544").Translate([Security.Principal.NTAccount]).Value.Split("\")[-1]
        $admins = @(([ADSI]"WinNT://./$gname,group").psbase.Invoke("Members") | ForEach-Object {
            $b = $_.GetType().InvokeMember("objectSid", "GetProperty", $null, $_, $null)
            (New-Object Security.Principal.SecurityIdentifier($b, 0)).Value })
    } catch { $admins = $null }
}
if ($null -eq $admins) { Fail "could not read the Administrators group to check $Account is not in it" }
if ($admins -contains $sid) { Fail "$Account is an administrator: a reset of it would change nothing" }
if ($admins -contains $lsid) { Fail "the lanes account $LanesUser is an administrator (run install\slot.ps1 -LanesUser with a standard account)" }
$prof = Get-CimInstance Win32_UserProfile | Where-Object { $_.SID -eq $sid } | Select-Object -First 1
if (-not $prof -or -not $prof.LocalPath) { Fail "$Account has no profile (it never signed in)" }
$profDir = ([string]$prof.LocalPath).TrimEnd('\')

function Test-Link($i) { ($i.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 }
function Long([string]$p) { if ($p.StartsWith("\\?\")) { $p } else { "\\?\" + $p } }
function Short([string]$p) { if ($p.StartsWith("\\?\")) { $p.Substring(4) } else { $p } }
function Invoke-Native([string]$Exe, [string[]]$A) {
    # a native tool's error text never ends the script here (Windows PowerShell 5.1 turns
    # redirected stderr into errors); its exit code is returned
    $eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { & $Exe @A 2>&1 | Out-Null; $rc = $LASTEXITCODE } catch { $rc = 1 } finally { $ErrorActionPreference = $eap }
    $global:LASTEXITCODE = 0
    return $rc
}
function Open-ForAdmin([string]$p) {
    # taken back by administrators (the item itself, never a link's target: /L): owned by
    # them, its own entries (a deny one included: it wins over any grant) replaced by what it
    # inherits, and a full grant to them. Never a file with another name (B-08): the owner and
    # ACL are the file's, whichever name they are changed through
    if (-not (Test-OneName $p)) { throw "$(Get-NamesText $p): not taken back; remove it by hand" }
    $null = Invoke-Native "icacls.exe" @((Short $p), "/setowner", "*S-1-5-32-544", "/L", "/C", "/Q")
    $null = Invoke-Native "icacls.exe" @((Short $p), "/reset", "/L", "/C", "/Q")
    $null = Invoke-Native "icacls.exe" @((Short $p), "/grant", "*S-1-5-32-544:(F)", "/L", "/C", "/Q")
}
function Get-Children([IO.DirectoryInfo]$d) {
    try { return @($d.EnumerateFileSystemInfos()) }
    catch { Open-ForAdmin $d.FullName; $d.Refresh(); return @($d.EnumerateFileSystemInfos()) }
}
function Remove-One([IO.FileSystemInfo]$i) {
    # read-only cleared (a folder's too, never through a link); closed to administrators:
    # taken back, then removed. A file with another name (B-08): neither (its attributes, owner
    # and ACL are the file's): that name goes only if it goes as it is, else the reset stops
    $one = Test-OneName $i.FullName
    for ($n = 0; $n -lt 2; $n++) {
        try {
            if ($one -and -not (Test-Link $i) -and ($i.Attributes -band [IO.FileAttributes]::ReadOnly)) {
                $i.Attributes = $i.Attributes -band (-bnot [IO.FileAttributes]::ReadOnly)
            }
            $i.Delete(); return
        } catch {
            if ($n) { throw }
            if (-not $one) { throw "$(Get-NamesText $i.FullName): it cannot be removed as it is; remove it by hand ($($_.Exception.Message))" }
            Open-ForAdmin $i.FullName; $i.Refresh()
        }
    }
}
function Remove-Tree([IO.DirectoryInfo]$d) {
    # a link inside goes on its own (never its target); everything else is removed
    foreach ($c in (Get-Children $d)) {
        if (Test-Link $c) { Remove-One $c; continue }
        if ($c -is [IO.DirectoryInfo]) { Remove-Tree $c; continue }
        Remove-One $c
    }
    Remove-One $d
}
function Remove-InProfile([string]$Rel) {
    # every folder from the profile down is a real folder (a link there: the reset stops)
    $p = $profDir
    $parts = $Rel.Split('\')
    for ($i = 0; $i -lt $parts.Count; $i++) {
        $p = Join-Path $p $parts[$i]
        $d = New-Object IO.DirectoryInfo (Long $p)
        if (-not $d.Exists) {
            $f = New-Object IO.FileInfo (Long $p)
            if ($f.Exists -and $i -eq $parts.Count - 1) { Remove-One $f; Say "removed $p" }
            return
        }
        if (Test-Link $d) {
            if ($i -eq $parts.Count - 1) { Remove-One $d; Say "removed the link $p"; return }
            Fail "$p in $Account's profile is a link: remove it by hand, then let the coordinator try again"
        }
    }
    Remove-Tree $d
    Say "removed $p"
}
function Clear-Folder([string]$Path, [scriptblock]$Which) {
    # what is in the folder (or what $Which picks) leaves, links as links; the folder stays
    $d = New-Object IO.DirectoryInfo (Long $Path)
    if (-not $d.Exists) { return }
    if (Test-Link $d) { Fail "$Path is a link: remove it, then let the coordinator try again" }
    foreach ($g in @(Get-Children $d | Where-Object $Which)) {
        if ((Test-Link $g) -or $g -isnot [IO.DirectoryInfo]) { Remove-One $g } else { Remove-Tree $g }
        Say "removed $(Short $g.FullName)"
    }
}
function Assert-NoLinks([string]$Path) {
    $stack = New-Object System.Collections.Stack
    $stack.Push((New-Object IO.DirectoryInfo (Long $Path)))
    while ($stack.Count) {
        $d = $stack.Pop()
        if (Test-Link $d) { Fail "$($d.FullName.Substring(4)) is a link: remove it, then let the coordinator try again" }
        foreach ($c in (Get-Children $d)) {
            if (Test-Link $c) { Fail "$($c.FullName.Substring(4)) is a link: remove it, then let the coordinator try again" }
            if ($c -is [IO.DirectoryInfo]) { $stack.Push($c); continue }
            # the deny below reaches every file by inheritance (B-08): one name each
            if (-not (Test-OneName $c.FullName)) { Fail "$(Get-NamesText $c.FullName): remove it, then let the coordinator try again" }
        }
    }
}

# what this reset disabled (administrators only): a retry enables it again
$markKey = "HKLM:\SOFTWARE\Foundry\StudioReset"
function Test-Mark([string]$s) { $null -ne (Get-ItemProperty -LiteralPath $markKey -Name $s -ErrorAction SilentlyContinue) }
function Set-Mark([string]$s) {
    if (-not (Test-Path -LiteralPath $markKey)) { $null = New-Item -Path $markKey -Force }
    $null = New-ItemProperty -LiteralPath $markKey -Name $s -Value 1 -PropertyType DWord -Force
}
function Clear-Mark([string]$s) { Remove-ItemProperty -LiteralPath $markKey -Name $s -ErrorAction SilentlyContinue }
function Stop-Account($User) {
    # disabled (marked first when this reset disables it), its sessions logged off, its
    # processes ended; returns whether it is to be enabled again at the end
    $s = $User.SID.Value
    $on = [bool]$User.Enabled -or (Test-Mark $s)
    if ($User.Enabled) { Set-Mark $s }
    try { Disable-LocalUser -SID $s } catch { Fail "could not disable $($User.Name) ($($_.Exception.Message))" }
    Say "disabled $($User.Name) (it stays so if anything below fails)"
    $who = "$env:COMPUTERNAME\$($User.Name)"
    $mine = { @(Get-Process -IncludeUserName -ErrorAction SilentlyContinue | Where-Object { $_.UserName -and $_.UserName -ieq $who }) }
    foreach ($n in @(& $mine | ForEach-Object { $_.SessionId } | Sort-Object -Unique | Where-Object { $_ -gt 0 })) {
        # a session whose desktop is another account's (runas): only this account's
        # processes there end, below; any other session of it is logged off, shell or not
        $theirs = @(Get-Process -IncludeUserName -Name explorer, sihost -ErrorAction SilentlyContinue |
                    Where-Object { $_.SessionId -eq $n -and -not ($_.UserName -and $_.UserName -ieq $who) })
        if ($theirs.Count) { Say "session $n is another account's: only $($User.Name)'s processes there end"; continue }
        $null = Invoke-Native "logoff.exe" @("$n")
        Say "logged off session $n"
    }
    $until = (Get-Date).AddSeconds(60)
    while ((& $mine).Count -and (Get-Date) -lt $until) { Start-Sleep -Seconds 2 }
    foreach ($p in (& $mine)) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
    $left = & $mine
    if ($left.Count) { Fail "$($left.Count) process(es) of $($User.Name) still run after its logoff ($(($left | Select-Object -First 3 | ForEach-Object { $_.ProcessName }) -join ', '))" }
    return $on
}

# 1. no sign-in, no ssh and nothing of theirs running while the rest runs
$studioOn = Stop-Account $u
if ($StudioOnly) {
    $lanesOn = $false
    Say "$Account is logged off ($LanesUser and its lanes stay: the same owner)"
} else {
    $lanesOn = Stop-Account $lu
    Say "$Account and $LanesUser are logged off"
}

# 2. the new password (its old Credential Manager entries become unreadable)
# (built a character at a time: a cmdlet's parameters may be written to PowerShell's own
# log by a module logging policy; a method call's are not)
try {
    $sec = New-Object System.Security.SecureString
    foreach ($ch in $pw.ToCharArray()) { $sec.AppendChar($ch) }
    $sec.MakeReadOnly()
    Set-LocalUser -SID $sid -Password $sec -PasswordNeverExpires $true
} catch { Fail "could not set $Account's password ($($_.Exception.Message))" } finally { $pw = $null; $sec = $null; $ch = $null }
[Console]::Out.WriteLine("studio password: set for $Account")

# 3. Roblox's sign-in and AutoSave files
try {
    foreach ($rel in "AppData\Local\Roblox\LocalStorage", "AppData\Local\Roblox\RobloxStudio\AutoSaves",
                     "Documents\ROBLOX\AutoSaves") { Remove-InProfile $rel }
} catch { Fail "could not remove Roblox's files from $Account's profile ($($_.Exception.Message))" }

# 4. the old owner's lane stores, game copies and game mirrors leave the slot
$lanes = Join-Path $Root "lanes"
$sd = Join-Path $Root "studio-slot"
$work = Join-Path $sd "work"
if (-not $StudioOnly) {
    try {
        # v0.181.351: the installer's .foundry-keep stays (the folder is never empty)
        Clear-Folder $lanes { $_.Name -ine ".foundry-keep" }
        Clear-Folder $work { $_.Name -ine ".foundry-keep" }
        Clear-Folder $sd { $_ -is [IO.DirectoryInfo] -and $_.Name -like "*.git" -and $_.Name -ine "foundry.git" }
    } catch { Fail "could not remove the old owner's lane stores, game copies and mirrors ($($_.Exception.Message))" }
}

# 5. the lane store and the game copies' folder locked against the Studio account (not under
#    -StudioOnly: they hold the owner's live work, and their deny is there from the move's reset
#    and the installer)
foreach ($t in @(if ($StudioOnly) { } else { $lanes, $work })) {
    if (-not (Test-Path -LiteralPath $t)) { continue }
    try { Assert-NoLinks $t } catch { Fail "could not check $t for links ($($_.Exception.Message))" }
    $rc = Invoke-Native "icacls.exe" @($t, "/deny", "*${sid}:(OI)(CI)RX", "/L", "/C", "/Q")
    if ($rc -ne 0) { Fail "icacls $t /deny exited $rc" }
    Say "locked $t against $Account"
}

# 6. both may sign in again (the Studio account with the new password only), unless an admin
#    had disabled one; the lanes account's client starts again
if ($lanesOn) {
    try { Enable-LocalUser -SID $lsid } catch { Fail "could not enable $LanesUser again ($($_.Exception.Message))" }
    Clear-Mark $lsid
    Say "enabled $LanesUser"
    try { Start-ScheduledTask -TaskName "Foundry lanes client" -ErrorAction Stop; Say "started the lanes account's client" }
    catch { Say "the task Foundry lanes client did not start ($($_.Exception.Message)): it starts at the next boot" }
} elseif (-not $StudioOnly) {
    Say "$LanesUser was disabled before the reset: it stays disabled (the slot's lanes and gates need it)"
}
if ($studioOn) {
    try { Enable-LocalUser -SID $sid } catch { Fail "could not enable $Account again ($($_.Exception.Message))" }
    Clear-Mark $sid
    Say "enabled $Account"
} else {
    Say "$Account was disabled before the reset: it stays disabled (enable it for the owner's sign-in)"
}
[Console]::Out.WriteLine("studio-reset: signed out")
exit 0
