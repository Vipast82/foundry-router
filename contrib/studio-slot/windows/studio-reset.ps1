# studio-reset.ps1 (v0.181.348, Roblox game factory plan D61; v0.181.353, D62): reset a Windows
# slot's Studio account, and make both its accounts' profiles again, when the slot changes
# users. Run by `foundry-slot reseed --signout` as the slot's
# administrator (the coordinator's ssh account, elevated), never by hand with a password typed
# on a command line: the new password is the first line of standard input (the coordinator made
# it and stored it in the router's secret store first; it is never printed here).
#
#   1. the Studio account and the lanes account are disabled (no sign-in, no ssh, nothing of
#      theirs running while the rest runs: neither can swap a folder for a link under what this
#      elevated script removes), their sessions logged off and every process of theirs ended;
#   2. the Studio account's password is set to the new one (its old Credential Manager entries
#      become unreadable) and set never to expire; "studio password: set for <account>" tells
#      the coordinator so; v0.181.354 (D62, C-5): the second line of standard input is the
#      coordinator's attempt id (16 lowercase hex digits), and the line is exactly
#      "studio password: set for <account> (attempt <attempt>)": the coordinator takes it only
#      with its own attempt;
#      v0.181.353 (D62): the lanes account gets a new random password too (never shown: it
#      signs in by ssh key and its client runs as an S4U task, neither needs it);
#   3. v0.181.353 (D62), fresh profiles: both accounts keep their names and SIDs (every grant,
#      task and ssh rule is bound to them), but their profiles are made again:
#      a. each profile is removed once Windows has unloaded it (up to 60 s after the logoff):
#         its folder, which must be a real folder directly in the profiles folder and not the
#         administrator's, with this reset's own walk (links removed as links, never followed),
#         and the folder its ProfileList <SID>.bak key names (the same checks); then Windows'
#         own removal of the profile (Win32_UserProfile; a failure is a warning when the
#         folder and keys are gone), then the ProfileList and ProfileGuid keys left. That takes the profile's registry (Run
#         keys, Environment), Startup, Credential Manager and DPAPI keys, Roblox's plugins,
#         versions and sign-in, npm caches, .gitconfig, .ssh and the agents' stores;
#      b. scheduled tasks that run as either account are removed, except "Foundry lanes
#         client" and "Foundry Studio client" as the installer registers them (root folder,
#         their own account, its venv python running foundry_client in C:\Foundry\app; a
#         task of that name that is not is removed too), and so are the BITS jobs either
#         account owns (removed by a one-shot task as SYSTEM: BITS refuses an ssh logon);
#      c. what either account owns in C:\Users\Public, C:\ProgramData and C:\Windows\Temp is
#         removed (each item's owner read without following a link; an item that cannot be
#         read is skipped and counted), and so is each account's recycle bin
#         (<drive>:\$Recycle.Bin\<SID>) on every fixed drive (a $Recycle.Bin that is a link
#         is removed as a link);
#      d. C:\Foundry\secrets (with secrets\lane), studio-slot\state, studio-slot\relay and the
#         Rokit home studio-slot\rokit are emptied (the .foundry-keep files stay);
#      e. Windows auto-logon as either account is turned off (its stored password removed);
#      f. a fresh profile is made for each account (userenv CreateProfile);
#      g. the mark SetupDue is set in HKLM\SOFTWARE\Foundry\StudioReset (account-setup.ps1,
#         run by the reseed, writes the accounts' client settings again and clears it), and
#         "studio-reset: profiles reset for <studio> and <lanes>" tells the reseed so.
#      v0.181.354 (D62): before the profiles go, the per-user Store app registrations of both
#      SIDs are removed (Get-AppxPackage -User <SID>, Remove-AppxPackage -User <SID>; system,
#      framework and non-removable packages stay; a failure is a warning line);
#      What stays: the two accounts and their SIDs, files they own anywhere else (other
#      folders of C:, other drives) and the entries other folders hold for their SIDs.
#      -StudioOnly touches no profile: only Roblox's sign-in and AutoSave files in the Studio
#      account's profile are removed (AppData\Local\Roblox\LocalStorage,
#      AppData\Local\Roblox\RobloxStudio\AutoSaves, Documents\ROBLOX\AutoSaves);
#   4. the old owner's lane stores (C:\Foundry\lanes\*), game copies (studio-slot\work\*) and
#      game mirrors (studio-slot\<Game>.git, not foundry.git) leave the slot (the reseed makes
#      the new game's mirror again, its first checkout the copy);
#   5. the lane store and the game copies' folder are locked against the Studio account (a deny
#      read entry, inherited);
#   6. both accounts are enabled again (only one this reset disabled: an account an admin had
#      disabled stays so). v0.181.353 (D62): the lanes account's client is no longer started
#      here; account-setup.ps1 starts it once its settings are written again.
# v0.181.353 (D62, B-14): the reset refuses a root without a lanes and a studio-slot folder
# (a wrong root would remove nothing and still say "signed out").
# Removals never follow a link: a link is removed as a link, a link on the way into the
# Studio account's profile stops the reset, and a file or folder closed to administrators is
# taken back first (icacls /setowner /L), unless it is a file with another name (a hard link,
# v0.181.351: never taken back, its attributes never changed; v0.181.353: that name alone is
# removed, read-only or not, its folder taken back once if that name does not go; the reset
# stops naming it if it still does not go). What this reset disabled is marked in
# HKLM\SOFTWARE\Foundry\StudioReset (administrators only), so a retry enables it again. A
# failure after step 1 stops there and leaves both accounts disabled (nobody signs in to a
# half-reset account); the coordinator's next try runs it all again with a new password. A
# failure before it changes nothing. One reset runs at a time (a lock file in
# C:\Foundry\.studio-reset, which only administrators and SYSTEM may open anything in: v0.181.354
# (D62, B-18) the folder and the file are given back to administrators first, their own entries
# replaced, so no entry another account set there survives; a later one waits for an earlier one, so the
# password staged last is the one set last). -StudioOnly: the same owner's sign-in reset again,
# the Studio account only (no lanes account, lane store or game copy is touched). To give a
# slot left half-reset back (both accounts disabled, the reseed dropped): as its administrator,
# Enable-LocalUser for each account named in HKLM\SOFTWARE\Foundry\StudioReset (by SID), then
# remove those SID values (v0.181.353: leave SetupDue, the next reseed's account-setup needs
# it); or run the reset again through the coordinator.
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
# v0.181.353 (D62, B-14): the Foundry root holds a lanes and a studio-slot folder, both real
# folders (not links); any other root is refused before anything changes
function Assert-FoundryRoot([string]$R) {
    foreach ($n in "lanes", "studio-slot") {
        try { $d = New-Object IO.DirectoryInfo ([IO.Path]::Combine($R, $n)); $ok = $d.Exists }
        catch { $ok = $false }
        if (-not $ok -or ($d.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Fail "$R is not the Foundry root (no lanes or studio-slot folder in it)"
        }
    }
}
# end of Assert-FoundryRoot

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
# v0.181.354 (D62, C-5): the coordinator's attempt id, the second line; the password line names
# it, so a result is never taken for another attempt's
$attempt = [Console]::In.ReadLine()
if (-not $attempt -or $attempt -cnotmatch '^[0-9a-f]{16}$') { $pw = $null; Fail "no attempt id on standard input's second line (16 lowercase hex digits)" }

$me = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not ([Security.Principal.WindowsPrincipal]$me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail "run it as the slot's administrator, elevated"
}
foreach ($n in $Account, $LanesUser) {
    if ($n -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$') { Fail "'$n' is not a local account name" }
}
if ($Account -ieq $LanesUser) { Fail "the Studio account $Account is the lanes account" }
$Root = $Root.Replace('/', '\').TrimEnd('\')
# v0.181.353 (D62, B-14): before the lock's folder is made in it
Assert-FoundryRoot $Root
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
# v0.181.354 (D62, B-18): the folder's owner and its own entries first (a folder made before the
# installer closed C:\Foundry could hold another account's owner and explicit entries, which
# /grant:r alone keeps): owned by administrators, its ACL reset, then nothing inherited and only
# administrators and SYSTEM; the lock file's owner and ACL too (it then inherits only those)
& icacls.exe $lockDir /setowner "*S-1-5-32-544" /L /C /Q 2>&1 | Out-Null
$ownRc = $LASTEXITCODE
& icacls.exe $lockDir /reset /L /C /Q 2>&1 | Out-Null
$resetRc = $LASTEXITCODE
& icacls.exe $lockDir /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L /C /Q 2>&1 | Out-Null
$aclRc = $LASTEXITCODE
$fileRc = 0
if ([IO.File]::Exists($lockPath)) {
    & icacls.exe $lockPath /setowner "*S-1-5-32-544" /L /C /Q 2>&1 | Out-Null
    $fileRc = $LASTEXITCODE
    if ($fileRc -eq 0) { & icacls.exe $lockPath /reset /L /C /Q 2>&1 | Out-Null; $fileRc = $LASTEXITCODE }
}
$ErrorActionPreference = $eap; $global:LASTEXITCODE = 0
if ($ownRc -ne 0) { Fail "could not give $lockDir back to administrators (icacls /setowner exited $ownRc)" }
if ($resetRc -ne 0) { Fail "could not reset the permissions of $lockDir (icacls /reset exited $resetRc)" }
if ($aclRc -ne 0) { Fail "could not close $lockDir to other accounts (icacls exited $aclRc)" }
if ($fileRc -ne 0) { Fail "could not give $lockPath back to administrators (icacls exited $fileRc)" }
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
$profDir = $null
if ($StudioOnly) {
    # -StudioOnly removes Roblox's files from the profile (a full reset removes the profile
    # itself, v0.181.353: none there is fine)
    $prof = Get-CimInstance Win32_UserProfile | Where-Object { $_.SID -eq $sid } | Select-Object -First 1
    if (-not $prof -or -not $prof.LocalPath) { Fail "$Account has no profile (it never signed in)" }
    $profDir = ([string]$prof.LocalPath).TrimEnd('\')
}
# v0.181.353 (D62): the system calls the fresh profiles need, loaded before anything changes:
# an item's owner read on a handle that never follows a link (FILE_FLAG_OPEN_REPARSE_POINT),
# userenv's CreateProfile, and the removal of one name of a file with several (every reset's
# removals use it)
try {
    if (-not ('FoundryResetProfiles' -as [type])) {
        Add-Type -TypeDefinition @'
#pragma warning disable 169, 414, 649
using System;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;
public static class FoundryResetProfiles {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFileW(string name, uint access, uint share,
        IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("advapi32.dll")]
    private static extern uint GetSecurityInfo(SafeFileHandle h, int type, uint info,
        out IntPtr owner, IntPtr group, IntPtr dacl, IntPtr sacl, out IntPtr sd);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool ConvertSidToStringSidW(IntPtr sid, out IntPtr text);
    [DllImport("kernel32.dll")]
    private static extern IntPtr LocalFree(IntPtr p);
    [StructLayout(LayoutKind.Sequential)]
    private struct DispositionEx { public uint Flags; }
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetFileInformationByHandle(SafeFileHandle h, int cls,
        ref DispositionEx info, uint size);
    [DllImport("userenv.dll", CharSet = CharSet.Unicode)]
    private static extern int CreateProfile(string pszUserSid, string pszUserName,
        StringBuilder pszProfilePath, uint cchProfilePath);
    // the owner's SID of the item itself (a link's own, never its target's); null when it
    // cannot be read
    public static string Owner(string path) {
        path = path.Replace('/', '\\');
        if (!path.StartsWith(@"\\?\")) { path = @"\\?\" + path; }
        // READ_CONTROL, share all, OPEN_EXISTING, the link itself, a folder too
        using (SafeFileHandle h = CreateFileW(path, 0x00020000, 7, IntPtr.Zero, 3,
                                              0x00200000 | 0x02000000, IntPtr.Zero)) {
            if (h.IsInvalid) { return null; }
            IntPtr owner, sd;
            // SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION
            if (GetSecurityInfo(h, 1, 1, out owner, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero,
                                out sd) != 0) { return null; }
            try {
                IntPtr text;
                if (owner == IntPtr.Zero || !ConvertSidToStringSidW(owner, out text)) { return null; }
                try { return Marshal.PtrToStringUni(text); } finally { LocalFree(text); }
            } finally { LocalFree(sd); }
        }
    }
    // one name of a file goes, nothing else of the file changes (its attributes, owner and
    // ACL are shared by every name): DELETE on the name itself (never a link's target), then
    // FileDispositionInfoEx with DELETE | POSIX_SEMANTICS | IGNORE_READONLY_ATTRIBUTE.
    // 0: gone; else the Win32 error
    public static int DeleteName(string path) {
        path = path.Replace('/', '\\');
        if (!path.StartsWith(@"\\?\")) { path = @"\\?\" + path; }
        using (SafeFileHandle h = CreateFileW(path, 0x00010000, 7, IntPtr.Zero, 3,
                                              0x00200000 | 0x02000000, IntPtr.Zero)) {
            if (h.IsInvalid) { return Marshal.GetLastWin32Error(); }
            DispositionEx d = new DispositionEx();
            d.Flags = 0x1 | 0x2 | 0x10;
            if (!SetFileInformationByHandle(h, 21, ref d, 4)) { return Marshal.GetLastWin32Error(); }
            return 0;
        }
    }
    // HRESULT: 0 made
    public static int Create(string sid, string name, StringBuilder path) {
        return CreateProfile(sid, name, path, (uint)path.Capacity);
    }
}
'@
    }
} catch { Fail "cannot load the profile calls here ($($_.Exception.Message))" }
# end of the profile calls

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
function Remove-NameOnly([string]$p) {
    # v0.181.353 (D62): one name of a file with several; 0 when it went, else the error
    try { return [FoundryResetProfiles]::DeleteName($p) } catch { return -1 }
}
function Remove-One([IO.FileSystemInfo]$i) {
    # read-only cleared (a folder's too, never through a link); closed to administrators:
    # taken back, then removed. A file with another name (B-08): neither (its attributes, owner
    # and ACL are the file's): that name goes only if it goes as it is, else the reset stops.
    # v0.181.353 (D62): such a name goes on its own (Remove-NameOnly), read-only or not, with
    # nothing of the file changed
    $one = Test-OneName $i.FullName
    if (-not $one -and $i -isnot [IO.DirectoryInfo]) {
        $e = Remove-NameOnly $i.FullName
        if ($e -eq 0) { return }
        try { $i.Delete(); return } catch { $why = $_.Exception.Message }
        # v0.181.353 (D62, security B2): its folder may deny administrators the removal of a
        # name in it (the old owner can set that): the folder (one name) is taken back, then
        # one more try
        $up = $i.Directory.FullName
        try { Open-ForAdmin $up } catch { $why = "its folder could not be taken back: $($_.Exception.Message)" }
        $e = Remove-NameOnly $i.FullName
        if ($e -eq 0) { return }
        throw "$(Get-NamesText $i.FullName): it cannot be removed as it is (error $e); remove it by hand ($why)"
    }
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

# v0.181.353 (D62): fresh profiles for both accounts on a change of user (step 3 on a full
# reset). Each part is a function of its own; the system calls they make go through the small
# functions just below (the tests replace those).
$ProfileListKey = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList"
$ProfileGuidKey = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileGuid"
$WinlogonKey = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
$ProfileWaitSeconds = 60
# the shared places where an account's files outlive its profile
$LeftoverRoots = @("C:\Users\Public", "C:\ProgramData", "C:\Windows\Temp")
# the installer's two tasks ("Foundry lanes client", "Foundry Studio client") stay when they
# are as install\slot.ps1 registers them (Test-KeptTask): their action's arguments
$KeptTaskArguments = "-m foundry_client run --headless"
function Get-RegValue([string]$Key, [string]$Name) {
    $p = Get-ItemProperty -LiteralPath $Key -Name $Name -ErrorAction SilentlyContinue
    if ($null -eq $p) { return $null }
    return $p.$Name
}
function Get-RegKeyNames([string]$Key) {
    if (-not (Test-Path -LiteralPath $Key)) { return @() }
    return @(Get-ChildItem -LiteralPath $Key -ErrorAction Stop | ForEach-Object { $_.PSChildName })
}
function Remove-RegKey([string]$Key) {
    if (Test-Path -LiteralPath $Key) { Remove-Item -LiteralPath $Key -Recurse -Force -ErrorAction Stop }
}
function Remove-RegValue([string]$Key, [string]$Name) {
    Remove-ItemProperty -LiteralPath $Key -Name $Name -ErrorAction SilentlyContinue
}
function Set-RegValue([string]$Key, [string]$Name, $Value, [string]$Type) {
    $null = New-ItemProperty -LiteralPath $Key -Name $Name -Value $Value -PropertyType $Type -Force -ErrorAction Stop
}
function Get-ProfilesDir {
    $v = Get-RegValue $ProfileListKey "ProfilesDirectory"
    if (-not $v) { return $null }
    return ([Environment]::ExpandEnvironmentVariables([string]$v)).TrimEnd('\')
}
function Get-OwnerSid([string]$p) { try { return [FoundryResetProfiles]::Owner($p) } catch { return $null } }
function Invoke-CreateProfile([string]$Sid, [string]$Name, [Text.StringBuilder]$Path) {
    return [FoundryResetProfiles]::Create($Sid, $Name, $Path)
}
function Test-RegKey([string]$Key) { Test-Path -LiteralPath $Key }
function Remove-WindowsProfile([string]$Sid) {
    # Windows' own profile removal (Win32_UserProfile.Delete); $Sid is checked by Test-LocalSid
    Get-CimInstance -ClassName Win32_UserProfile -Filter "SID='$Sid'" -ErrorAction Stop | Remove-CimInstance -ErrorAction Stop
}
# a one-shot scheduled task (the BITS step runs as SYSTEM: BITS refuses an ssh logon's
# manager calls, 0x800704DD): registered, started, its state and last result read, removed
function Register-OneShotTask([string]$Name, [string]$Exe, [string]$Arguments, [string]$UserId,
                              [string]$LogonType, [string]$RunLevel) {
    $act = New-ScheduledTaskAction -Execute $Exe -Argument $Arguments
    $prin = New-ScheduledTaskPrincipal -UserId $UserId -LogonType $LogonType -RunLevel $RunLevel
    $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries
    $null = Register-ScheduledTask -TaskName $Name -TaskPath "\" -Action $act -Principal $prin -Settings $set -ErrorAction Stop
}
function Start-OneShotTask([string]$Name) { Start-ScheduledTask -TaskName $Name -TaskPath "\" -ErrorAction Stop }
function Get-OneShotTaskState([string]$Name) { [string](Get-ScheduledTask -TaskName $Name -TaskPath "\" -ErrorAction Stop).State }
function Get-OneShotTaskResult([string]$Name) { [int64](Get-ScheduledTaskInfo -TaskName $Name -TaskPath "\" -ErrorAction Stop).LastTaskResult }
function Unregister-OneShotTask([string]$Name) { Unregister-ScheduledTask -TaskName $Name -TaskPath "\" -Confirm:$false -ErrorAction Stop }
$BitsWaitSeconds = 120
# the fixed drives, each with its recycle bin
$RecycleDrives = @()
try { $RecycleDrives = @([IO.DriveInfo]::GetDrives() | Where-Object { $_.DriveType -eq [IO.DriveType]::Fixed } |
                         ForEach-Object { $_.RootDirectory.FullName }) } catch { }
function Test-LocalSid([string]$s) { $s -match '^S-1-5-21-\d+-\d+-\d+-\d+$' }

function Remove-ProfileFolder([string]$Name, [string]$Sid, [string]$Path, [string]$Dir, $All, [string]$What) {
    # one profile folder of the account: a real folder directly in the profiles folder, no
    # other account's (nor the administrator's), removed with this reset's own walk
    $lp = ([Environment]::ExpandEnvironmentVariables($Path)).TrimEnd('\')
    $parent = $null; $leaf = $null
    try { $parent = [IO.Path]::GetDirectoryName($lp); $leaf = [IO.Path]::GetFileName($lp) } catch { }
    if ($lp -notmatch '^[A-Za-z]:\\' -or $lp -match '/|\\\.\.?(\\|$)' -or -not $leaf -or
        -not $parent -or $parent -ine $Dir) {
        Fail "$Name's $What $lp is not a folder directly in the profiles folder $($Dir): remove it by hand"
    }
    $theirs = @($All | Where-Object { $_.SID -ne $Sid -and $_.LocalPath -and
                                      ([string]$_.LocalPath).TrimEnd('\') -ieq $lp })
    if ($theirs.Count -or ($env:USERPROFILE -and $env:USERPROFILE.TrimEnd('\') -ieq $lp)) {
        Fail "$Name's $What $lp is also another account's (or the administrator's): remove it by hand"
    }
    $d = New-Object IO.DirectoryInfo (Long $lp)
    if ($d.Exists) {
        if (Test-Link $d) { Fail "$Name's $What $lp is a link: remove it by hand, then let the coordinator try again" }
        Remove-Tree $d
        Say "removed $Name's $What $lp"
    } elseif ((New-Object IO.FileInfo (Long $lp)).Exists) {
        Fail "$Name's $What $lp is a file: remove it by hand, then let the coordinator try again"
    } else {
        Say "$Name's $What folder $lp is gone already"
    }
    return $lp
}
# end of Remove-ProfileFolder

function Remove-Profile([string]$Name, [string]$Sid, [string]$AdminSid) {
    # a. the account's profile, once Windows has unloaded it: its folder (a real folder
    # directly in the profiles folder, not the administrator's) with this reset's own walk,
    # and the folder its ProfileList <SID>.bak key names (the same checks); then Windows' own
    # removal of the profile (Win32_UserProfile, only once the walk emptied the folder: it
    # could follow a link); then whatever ProfileList and ProfileGuid keys are left. No
    # profile (it never signed in): nothing to remove but stale keys
    if (-not (Test-LocalSid $Sid)) { Fail "'$Sid' is not a local account's SID" }
    if ($AdminSid -and $Sid -eq $AdminSid) { Fail "$Name is the account running this" }
    $dir = Get-ProfilesDir
    if (-not $dir -or $dir -notmatch '^[A-Za-z]:\\[^\\/]') { Fail "the profiles folder could not be read from the registry" }
    $until = (Get-Date).AddSeconds($ProfileWaitSeconds)
    while ($true) {
        $all = @(Get-CimInstance -ClassName Win32_UserProfile)
        $p = $all | Where-Object { $_.SID -eq $Sid } | Select-Object -First 1
        if (-not $p -or -not $p.Loaded) { break }
        if ((Get-Date) -ge $until) {
            Fail "$Name's profile is still loaded $ProfileWaitSeconds s after its logoff (a service may hold it): restart the slot, then let the coordinator try again"
        }
        Start-Sleep -Seconds 1
    }
    $main = $null
    if ($p -and $p.LocalPath) { $main = [string]$p.LocalPath }
    else { $main = [string](Get-RegValue "$ProfileListKey\$Sid" "ProfileImagePath") }
    $bak = [string](Get-RegValue "$ProfileListKey\$Sid.bak" "ProfileImagePath")
    $gone = @()
    if ($main) { $gone += @(Remove-ProfileFolder $Name $Sid $main $dir $all "profile")[-1] }
    else { Say "$Name has no profile (it never signed in): nothing to remove" }
    if ($bak) { $gone += @(Remove-ProfileFolder $Name $Sid $bak $dir $all "old profile (ProfileList .bak)")[-1] }
    # Windows' own removal of what it keeps for the profile; its failure is a warning while the
    # folder and the keys are gone afterwards (removed below)
    if (@(Get-CimInstance -ClassName Win32_UserProfile | Where-Object { $_.SID -eq $Sid }).Count) {
        try { Remove-WindowsProfile $Sid; Say "Windows removed $Name's profile entry" }
        catch { Say "warning: Windows could not remove $Name's profile entry ($($_.Exception.Message)): its keys are removed here" }
    }
    foreach ($k in "$ProfileListKey\$Sid", "$ProfileListKey\$Sid.bak") {
        Remove-RegKey $k
    }
    foreach ($g in @(Get-RegKeyNames $ProfileGuidKey)) {
        if ([string](Get-RegValue "$ProfileGuidKey\$g" "SidString") -eq $Sid) { Remove-RegKey "$ProfileGuidKey\$g" }
    }
    foreach ($k in "$ProfileListKey\$Sid", "$ProfileListKey\$Sid.bak") {
        if (Test-RegKey $k) { Fail "$Name's profile key $k is still there: remove it by hand" }
    }
    foreach ($f in $gone) {
        if ((New-Object IO.DirectoryInfo (Long $f)).Exists) { Fail "$Name's profile folder $f is still there: remove it by hand" }
    }
    Say "removed $Name's profile keys"
}
# end of Remove-Profile

function Test-KeptTask($Task, [string]$Name, [string]$Sid, [string]$R) {
    # v0.181.353 (D62, security B1): one of the installer's two tasks is kept only as the
    # installer registers it (install\slot.ps1): in the root folder, run as its own account,
    # every action <Root>\venv\Scripts\python(w).exe -m foundry_client run --headless in
    # <Root>\app. A task of that name the account made itself is not the installer's
    if ([string]$Task.TaskPath -ne "\") { return $false }
    $uid = [string]$Task.Principal.UserId
    if (-not ($uid -ieq $Sid -or $uid -ieq $Name -or $uid -ieq "$env:COMPUTERNAME\$Name" -or $uid -ieq ".\$Name")) {
        return $false
    }
    $acts = @($Task.Actions)
    if (-not $acts.Count) { return $false }
    $exes = @([IO.Path]::Combine($R, "venv\Scripts\python.exe"), [IO.Path]::Combine($R, "venv\Scripts\pythonw.exe"))
    foreach ($a in $acts) {
        $exe = ([string]$a.Execute).Trim().Trim('"')
        if (-not ($exes -contains $exe)) { return $false }
        if (([string]$a.Arguments).Trim() -ne $KeptTaskArguments) { return $false }
        if (([string]$a.WorkingDirectory).Trim().Trim('"').TrimEnd('\') -ine [IO.Path]::Combine($R, "app")) { return $false }
    }
    return $true
}
# end of Test-KeptTask

function Remove-AccountTasks([string[]]$Names, [string[]]$Sids, [string]$R) {
    # b. every scheduled task that runs as either account (by name, COMPUTER\name or SID),
    # except the installer's own two as it registers them ($Names and $Sids: the Studio
    # account, then the lanes account)
    $who = @()
    foreach ($n in $Names) { $who += $n; $who += "$env:COMPUTERNAME\$n"; $who += ".\$n" }
    $who += $Sids
    foreach ($t in @(Get-ScheduledTask -ErrorAction Stop)) {
        $uid = [string]$t.Principal.UserId
        if (-not $uid -or -not ($who -contains $uid)) { continue }
        $tn = "$($t.TaskPath)$($t.TaskName)"
        $why = "it ran as $uid"
        if ([string]$t.TaskName -ceq "Foundry Studio client" -or [string]$t.TaskName -ceq "Foundry lanes client") {
            $k = 0
            if ([string]$t.TaskName -ceq "Foundry lanes client") { $k = 1 }
            if (Test-KeptTask $t $Names[$k] $Sids[$k] $R) { continue }
            $why = "named as the installer's task, but its folder, account or action is not the installer's; it ran as $uid"
        }
        try { Unregister-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -Confirm:$false -ErrorAction Stop }
        catch { Fail "could not remove the scheduled task $tn that runs as $uid ($($_.Exception.Message))" }
        Say "removed task $tn ($why)"
    }
}
# end of Remove-AccountTasks

function Get-BitsCommand([string[]]$Names) {
    # the fixed command the SYSTEM task runs: every BITS job whose owner is COMPUTER\<name>
    # (any case) of these accounts goes; exit 0 done, 1 when the list cannot be read or a job
    # does not go. Only the names go into it, checked as local account names first
    foreach ($n in $Names) {
        if ($n -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$') { Fail "'$n' is not a local account name" }
    }
    $list = ($Names | ForEach-Object { "'$_'" }) -join ", "
    return @"
`$ErrorActionPreference = 'Stop'
try {
    Import-Module BitsTransfer
    `$who = @(@($list) | ForEach-Object { `$env:COMPUTERNAME + '\' + `$_ })
    `$jobs = @(Get-BitsTransfer -AllUsers)
} catch { exit 1 }
foreach (`$j in `$jobs) {
    `$o = [string]`$j.OwnerAccount
    if (-not `$o -or -not (`$who -contains `$o)) { continue }
    try { Remove-BitsTransfer -BitsJob `$j } catch { exit 1 }
}
exit 0
"@
}
# end of Get-BitsCommand

function Remove-AccountBitsJobs([string[]]$Names) {
    # b. every BITS job either account owns: a job left would download as the account for the
    # next owner. Run as SYSTEM in a one-shot task (BITS refuses an ssh logon's manager calls),
    # waited for up to $BitsWaitSeconds, removed in any case. Any end but 0 stops the reset
    # (the accounts stay disabled)
    $cmd = Get-BitsCommand $Names
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($cmd))
    $exe = [IO.Path]::Combine($env:SystemRoot, "System32\WindowsPowerShell\v1.0\powershell.exe")
    $rb = New-Object byte[] 4
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create(); $rng.GetBytes($rb); $rng.Dispose()
    $tn = "Foundry reset bits " + (($rb | ForEach-Object { $_.ToString("x2") }) -join "")
    $done = $false; $rc = $null
    try {
        try {
            Register-OneShotTask $tn $exe "-NoProfile -NonInteractive -EncodedCommand $enc" "S-1-5-18" "ServiceAccount" "Highest"
            Start-OneShotTask $tn
        } catch { Fail "could not start the task that removes the accounts' BITS jobs ($($_.Exception.Message))" }
        $until = (Get-Date).AddSeconds($BitsWaitSeconds)
        while ($true) {
            $st = Get-OneShotTaskState $tn
            $rc = Get-OneShotTaskResult $tn
            # 0x41301: running; 0x41303: not run yet
            if ($st -ne "Running" -and $st -ne "Queued" -and $rc -ne 267009 -and $rc -ne 267011) { $done = $true; break }
            if ((Get-Date) -ge $until) { break }
            Start-Sleep -Seconds 1
        }
    } finally {
        try { Unregister-OneShotTask $tn } catch { Say "warning: could not remove the task $tn ($($_.Exception.Message)): remove it by hand" }
    }
    if (-not $done) { Fail "the task that removes the accounts' BITS jobs did not finish in $BitsWaitSeconds s" }
    if ($rc -ne 0) { Fail "the accounts' BITS jobs could not all be removed (the SYSTEM task ended with ${rc}: the list could not be read or a job would not go)" }
    Say "removed the accounts' BITS jobs (as SYSTEM)"
}
# end of Remove-AccountBitsJobs

function Remove-OwnedLeftovers([hashtable]$Owners) {
    # c. what either account owns in the shared places ($LeftoverRoots): each item's owner is
    # read on the item itself (a link's own, never its target's); an item owned by either
    # account goes whole (a folder with all in it, links as links); into any other folder
    # (never a link) the walk goes on. An item that cannot be read is skipped and counted
    foreach ($s in $Owners.Keys) { if (-not (Test-LocalSid $s)) { Fail "'$s' is not a local account's SID" } }
    if (-not $Owners.Count) { Fail "no account to remove leftovers of" }
    $skipped = 0
    foreach ($r in $LeftoverRoots) {
        $top = New-Object IO.DirectoryInfo (Long $r)
        if (-not $top.Exists) { continue }
        if (Test-Link $top) { Say "$r is a link: not searched"; continue }
        $stack = New-Object System.Collections.Stack
        $stack.Push($top)
        while ($stack.Count) {
            $d = $stack.Pop()
            try { $kids = @($d.EnumerateFileSystemInfos()) } catch { $skipped++; continue }
            foreach ($c in $kids) {
                $o = Get-OwnerSid $c.FullName
                if (-not $o) { $skipped++; continue }
                if ($Owners.ContainsKey($o)) {
                    try {
                        if ((Test-Link $c) -or $c -isnot [IO.DirectoryInfo]) { Remove-One $c } else { Remove-Tree $c }
                    } catch { Fail "could not remove $(Short $c.FullName), which $($Owners[$o]) owns ($($_.Exception.Message))" }
                    Say "removed $(Short $c.FullName) ($($Owners[$o]) owned it)"
                    continue
                }
                if ($c -is [IO.DirectoryInfo] -and -not (Test-Link $c)) { $stack.Push($c) }
            }
        }
    }
    if ($skipped) { Say "skipped $skipped items that could not be read" }
}
# end of Remove-OwnedLeftovers

function Remove-RecycleBins([hashtable]$Owners) {
    # c. each account's recycle bin on every fixed drive (<drive>:\$Recycle.Bin\<SID>), with
    # this reset's own walk; a link there is removed as a link; a drive without one is fine
    foreach ($s in $Owners.Keys) { if (-not (Test-LocalSid $s)) { Fail "'$s' is not a local account's SID" } }
    foreach ($dr in $RecycleDrives) {
        $bin = [IO.Path]::Combine([string]$dr, '$Recycle.Bin')
        $bd = New-Object IO.DirectoryInfo (Long $bin)
        if (-not $bd.Exists) { continue }
        if (Test-Link $bd) {
            # never followed: a link there (an account could make one on a drive without a bin)
            # is removed as a link
            try { Remove-One $bd } catch { Fail "could not remove the link $bin ($($_.Exception.Message))" }
            Say "removed the link $bin"
            continue
        }
        foreach ($s in $Owners.Keys) {
            $p = [IO.Path]::Combine($bin, $s)
            $d = New-Object IO.DirectoryInfo (Long $p)
            $f = New-Object IO.FileInfo (Long $p)
            if (-not $d.Exists -and -not $f.Exists) { continue }
            try {
                if ($d.Exists -and -not (Test-Link $d)) { Remove-Tree $d }
                elseif ($d.Exists) { Remove-One $d }
                else { Remove-One $f }
            } catch { Fail "could not remove $($Owners[$s])'s recycle bin $p ($($_.Exception.Message))" }
            Say "removed $($Owners[$s])'s recycle bin $p"
        }
    }
}
# end of Remove-RecycleBins

function Clear-FoundryFolders([string]$R) {
    # d. the folders below the Foundry root another account writes in, emptied (the
    # installer's .foundry-keep files stay; secrets\lane, a real folder, stays and is emptied
    # too; any of them a link: the reset stops)
    $lane = [IO.Path]::Combine($R, "secrets\lane")
    $ld = New-Object IO.DirectoryInfo (Long $lane)
    if ($ld.Exists -and -not (Test-Link $ld)) {
        Clear-Folder $lane { -not ($_.Name -ieq ".foundry-keep" -and $_ -isnot [IO.DirectoryInfo] -and -not (Test-Link $_)) }
    }
    Clear-Folder ([IO.Path]::Combine($R, "secrets")) {
        -not ($_.Name -ieq ".foundry-keep" -and $_ -isnot [IO.DirectoryInfo] -and -not (Test-Link $_)) -and
        -not ($_.Name -ieq "lane" -and $_ -is [IO.DirectoryInfo] -and -not (Test-Link $_))
    }
    foreach ($rel in "studio-slot\state", "studio-slot\relay", "studio-slot\rokit") {
        Clear-Folder ([IO.Path]::Combine($R, $rel)) { -not ($_.Name -ieq ".foundry-keep" -and $_ -isnot [IO.DirectoryInfo] -and -not (Test-Link $_)) }
    }
}
# end of Clear-FoundryFolders

function Clear-AutoLogon([string[]]$Names) {
    # e. Windows auto-logon as either account: its stored password removed, auto-logon off
    $n = [string](Get-RegValue $WinlogonKey "DefaultUserName")
    if (-not $n) { return }
    foreach ($a in $Names) {
        if ($n -ieq $a -or $n -ieq "$env:COMPUTERNAME\$a" -or $n -ieq ".\$a") {
            Remove-RegValue $WinlogonKey "DefaultPassword"
            Set-RegValue $WinlogonKey "AutoAdminLogon" "0" "String"
            Say "turned off Windows auto-logon as $a (its stored password removed)"
            return
        }
    }
}
# end of Clear-AutoLogon

function New-FreshProfile([string]$Name, [string]$Sid) {
    # f. a fresh profile (userenv CreateProfile; HRESULT 0: made)
    $sb = New-Object System.Text.StringBuilder 260
    $hr = [int](Invoke-CreateProfile $Sid $Name $sb)
    if ($hr -ne 0) { Fail ("could not make a fresh profile for {0} (CreateProfile 0x{1:X8})" -f $Name, $hr) }
    Say "made a fresh profile for $Name ($($sb.ToString()))"
}
# end of New-FreshProfile

# v0.181.354 (D62): the account's per-user Store app registrations (the Appx cmdlets, replaced
# in the tests): listed by its SID, each removed for that SID only
function Get-UserAppx([string]$Sid) { @(Get-AppxPackage -User $Sid -ErrorAction Stop) }
function Remove-UserAppx([string]$FullName, [string]$Sid) { Remove-AppxPackage -Package $FullName -User $Sid -ErrorAction Stop }
function Remove-AccountAppx([string]$Name, [string]$Sid) {
    # every package registered for the account that can go: not a system app, not a framework
    # (it goes with the last package using it), not one Windows marks non-removable. Each
    # failure, and a list that cannot be read, is a warning line: the reset goes on (the fresh
    # profile gets the machine's provisioned apps at its first sign-in)
    if (-not (Test-LocalSid $Sid)) { Fail "'$Sid' is not a local account's SID" }
    try { $pk = @(Get-UserAppx $Sid) }
    catch { Say "warning: could not list $Name's Store apps ($($_.Exception.Message)): they stay registered for its SID"; return }
    $n = 0; $bad = 0
    foreach ($p in $pk) {
        if (-not $p -or -not $p.PackageFullName) { continue }
        if ([string]$p.SignatureKind -eq "System" -or $p.IsFramework -or $p.NonRemovable) { continue }
        $fn = ([string]$p.PackageFullName) -replace '[\x00-\x1f\x7f]', ' '
        try { Remove-UserAppx ([string]$p.PackageFullName) $Sid; $n++ }
        catch {
            $bad++
            if ($bad -le 5) { Say "warning: could not remove the Store app $fn for $Name ($($_.Exception.Message))" }
        }
    }
    if ($bad -gt 5) { Say "warning: $($bad - 5) more of $Name's Store apps could not be removed" }
    Say "removed $n Store app registration(s) of $Name"
}
# end of Remove-AccountAppx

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
# v0.181.354 (D62, C-5): bound to the coordinator's attempt (foundry-slot forwards only this form)
[Console]::Out.WriteLine("studio password: set for $Account (attempt $attempt)")
# v0.181.353 (D62): the lanes account gets a new random password too, never shown (it signs in
# by ssh key and its client runs as an S4U task): 24 random bytes, base64url, drawn again until
# it holds an upper case letter, a lower case letter and a digit (Windows' complexity rule),
# built into the SecureString a character at a time as above
if (-not $StudioOnly) {
    try {
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
        $rb = New-Object byte[] 24
        for ($n = 0; $n -lt 20; $n++) {
            $rng.GetBytes($rb)
            $lanesPw = [Convert]::ToBase64String($rb).TrimEnd('=').Replace('+', '-').Replace('/', '_')
            if ($lanesPw -cmatch '[A-Z]' -and $lanesPw -cmatch '[a-z]' -and $lanesPw -match '[0-9]') { break }
        }
        $rng.Dispose()
        $lsec = New-Object System.Security.SecureString
        foreach ($lch in $lanesPw.ToCharArray()) { $lsec.AppendChar($lch) }
        $lsec.MakeReadOnly()
        Set-LocalUser -SID $lsid -Password $lsec -PasswordNeverExpires $true
    } catch { Fail "could not set $LanesUser's password ($($_.Exception.Message))" } finally {
        $lanesPw = $null; $lsec = $null; $lch = $null; if ($rb) { [Array]::Clear($rb, 0, $rb.Length) }
    }
    Say "set a new password for $LanesUser (never shown: it signs in by key and S4U only)"
}

# 3. Roblox's sign-in and AutoSave files (-StudioOnly); v0.181.353 (D62): on a full reset both
#    accounts' profiles are made again (the header's 3a-3g)
if ($StudioOnly) {
    try {
        foreach ($rel in "AppData\Local\Roblox\LocalStorage", "AppData\Local\Roblox\RobloxStudio\AutoSaves",
                         "Documents\ROBLOX\AutoSaves") { Remove-InProfile $rel }
    } catch { Fail "could not remove Roblox's files from $Account's profile ($($_.Exception.Message))" }
} else {
    $adminSid = $me.User.Value
    # v0.181.354 (D62): the Store app registrations of both SIDs, while their profiles are still
    # there (Windows keeps them apart from the profile folder)
    foreach ($ax in @(@($Account, $sid), @($LanesUser, $lsid))) {
        try { Remove-AccountAppx $ax[0] $ax[1] }
        catch { Say "warning: could not remove $($ax[0])'s Store apps ($($_.Exception.Message))" }
    }
    try {
        Remove-Profile $Account $sid $adminSid
        Remove-Profile $LanesUser $lsid $adminSid
    } catch { Fail "could not remove the old profiles ($($_.Exception.Message))" }
    try { Remove-AccountTasks @($Account, $LanesUser) @($sid, $lsid) $Root }
    catch { Fail "could not remove the accounts' scheduled tasks ($($_.Exception.Message))" }
    try { Remove-AccountBitsJobs @($Account, $LanesUser) }
    catch { Fail "could not remove the accounts' BITS jobs ($($_.Exception.Message))" }
    try { Remove-OwnedLeftovers @{ $sid = $Account; $lsid = $LanesUser } }
    catch { Fail "could not remove what the accounts own in the shared folders ($($_.Exception.Message))" }
    try { Remove-RecycleBins @{ $sid = $Account; $lsid = $LanesUser } }
    catch { Fail "could not remove the accounts' recycle bins ($($_.Exception.Message))" }
    try { Clear-FoundryFolders $Root }
    catch { Fail "could not empty the Foundry folders the accounts write in ($($_.Exception.Message))" }
    try { Clear-AutoLogon @($Account, $LanesUser) }
    catch { Fail "could not turn off Windows auto-logon ($($_.Exception.Message))" }
    try {
        New-FreshProfile $Account $sid
        New-FreshProfile $LanesUser $lsid
    } catch { Fail "could not make the fresh profiles ($($_.Exception.Message))" }
    # account-setup.ps1 (run by the reseed) writes the accounts' client settings again and
    # clears the mark only once it succeeded
    try { Set-Mark "SetupDue" } catch { Fail "could not mark the accounts' setup as due ($($_.Exception.Message))" }
    Say "profiles reset for $Account and $LanesUser"
}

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
#    had disabled one. v0.181.353 (D62): a full reset no longer starts the lanes account's
#    client: account-setup.ps1 starts it once that account's settings are written again
if ($lanesOn) {
    try { Enable-LocalUser -SID $lsid } catch { Fail "could not enable $LanesUser again ($($_.Exception.Message))" }
    Clear-Mark $lsid
    Say "enabled $LanesUser"
}
if (-not $StudioOnly) {
    Say "the lanes account's client starts after its settings are written again (account-setup)"
}
if (-not $lanesOn -and -not $StudioOnly) {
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
