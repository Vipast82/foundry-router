"""v0.181.353 (D62 part 1): a Windows slot's change of user makes both accounts' profiles again.

studio-reset.ps1, full reset (never -StudioOnly): the Foundry root is checked first (B-14); the
lanes account gets a new random password; both profiles are removed link-safely (the reset's own
walk) with their ProfileList and ProfileGuid keys; the accounts' scheduled tasks (but the
installer's two), what they own in the shared folders and the Foundry folders they write in go;
auto-logon as them is turned off; fresh profiles are made, SetupDue is marked and the "profiles
reset" line printed; the lanes client is no longer started by the reset.

Nothing here changes an account, a profile, an ACL, the registry or a task on this PC: the
script's own functions are cut from its text and run with -File on folders of the test, with the
system calls (Get-CimInstance, the registry functions, the task cmdlets, the owner read,
CreateProfile, Set-Mark, the take-back) replaced by stand-ins defined after them that record
their calls."""
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "contrib" / "studio-slot" / "windows" / "studio-reset.ps1"
PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]
needs_ps = pytest.mark.skipif(not SHELLS, reason="no PowerShell")

SID_S = "S-1-5-21-111-222-333-1001"
SID_L = "S-1-5-21-111-222-333-1002"
SID_A = "S-1-5-21-111-222-333-500"
PLK = r"HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList"
PGK = r"HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileGuid"
WLK = r"HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"

HEAD = ("$ErrorActionPreference = 'Stop'\n"
        "function Say([string]$t) { [Console]::Out.WriteLine(\"studio-reset: $t\") }\n"
        "function Fail([string]$t) { [Console]::Out.WriteLine(\"studio-reset: FAIL $t\"); exit 1 }\n")

# the stand-ins, defined after the script's functions (a later definition wins); every call
# that would change this PC is recorded as a "STUB ..." line instead
STUBS = r"""
$global:reg = @{}
$global:folders = @{}
$global:owners = @{}
$global:unreadable = @()
$global:profiles = @()
$global:cimCalls = 0
$global:tasks = @()
$global:createHr = 0
$global:taskStates = @('Ready')
$global:taskResults = @(0)
$global:taskCalls = 0
$global:taskRegisterFails = $false
$global:taskStartFails = $false
$global:winDeleteFails = $false
$global:keepKeys = $false
# never a real drive's recycle bin here
$RecycleDrives = @()
function Rec([string]$t) { [Console]::Out.WriteLine("STUB $t") }
function Open-ForAdmin([string]$p) { Rec "take-back $p"; throw "no ACL change in a test: $p" }
function Get-RegValue([string]$Key, [string]$Name) {
    if ($global:reg.ContainsKey($Key)) { return $global:reg[$Key][$Name] }
    return $null
}
function Get-RegKeyNames([string]$Key) {
    $pre = "$Key\"
    return @($global:reg.Keys | Where-Object { $_.StartsWith($pre) -and $_.Substring($pre.Length) -notmatch '\\' } |
             ForEach-Object { $_.Substring($pre.Length) })
}
function Remove-RegKey([string]$Key) {
    if (-not $global:reg.ContainsKey($Key)) { return }
    if (-not $global:keepKeys) { $global:reg.Remove($Key) }
    $leaf = ($Key.Split('\')[-1]) -replace '\.bak$', ''
    $gone = 'n/a'
    if ($global:folders.ContainsKey($leaf)) { $gone = -not (Test-Path -LiteralPath $global:folders[$leaf]) }
    Rec "remove-key $Key gone=$gone"
}
function Test-RegKey([string]$Key) { $global:reg.ContainsKey($Key) }
function Remove-RegValue([string]$Key, [string]$Name) { Rec "remove-value $Key $Name" }
function Remove-WindowsProfile([string]$Sid) {
    $gone = 'n/a'
    if ($global:folders.ContainsKey($Sid)) { $gone = -not (Test-Path -LiteralPath $global:folders[$Sid]) }
    Rec "windows-delete $Sid gone=$gone"
    if ($global:winDeleteFails) { throw "the profile is in use" }
}
function Register-OneShotTask([string]$Name, [string]$Exe, [string]$Arguments, [string]$UserId,
                              [string]$LogonType, [string]$RunLevel) {
    if ($global:taskRegisterFails) { throw "access denied" }
    Rec "task-register $Name|$Exe|$UserId|$LogonType|$RunLevel|$Arguments"
}
function Start-OneShotTask([string]$Name) { if ($global:taskStartFails) { throw "cannot start" }; Rec "task-start $Name" }
function Get-OneShotTaskState([string]$Name) {
    $i = [Math]::Min($global:taskCalls, $global:taskStates.Count - 1)
    $global:taskCalls++
    Rec "task-state $($global:taskStates[$i])"
    return $global:taskStates[$i]
}
function Get-OneShotTaskResult([string]$Name) {
    return $global:taskResults[[Math]::Min($global:taskCalls - 1, $global:taskResults.Count - 1)]
}
function Unregister-OneShotTask([string]$Name) { Rec "task-unregister $Name" }
function Set-RegValue([string]$Key, [string]$Name, $Value, [string]$Type) { Rec "set-value $Key $Name=$Value $Type" }
function Get-CimInstance {
    $global:cimCalls++
    foreach ($p in $global:profiles) {
        [pscustomobject]@{ SID = $p.SID; LocalPath = $p.LocalPath; Loaded = ($p.LoadedCalls -ge $global:cimCalls) }
    }
}
function Get-ScheduledTask { $global:tasks }
function Unregister-ScheduledTask([string]$TaskName, [string]$TaskPath) { Rec "unregister $TaskPath$TaskName" }
function Get-OwnerSid([string]$p) {
    $s = $p
    if ($s.StartsWith('\\?\')) { $s = $s.Substring(4) }
    Rec "owner $s"
    if ($global:unreadable -contains $s) { return $null }
    if ($global:owners.ContainsKey($s)) { return $global:owners[$s] }
    return 'S-1-5-32-544'
}
function Invoke-CreateProfile([string]$Sid, [string]$Name, [Text.StringBuilder]$Path) {
    [void]$Path.Append("C:\Users\$Name")
    Rec "create-profile $Name $Sid"
    return $global:createHr
}
function Set-Mark([string]$s) { Rec "set-mark $s" }
function Start-Sleep { }
"""


def _src():
    return SCRIPT.read_text(encoding="utf-8")


def _csharp(s):
    """The script's own D62 Add-Type source (owner read, CreateProfile, one name's removal)."""
    i = s.index("public static class FoundryResetProfiles")
    return s[s.rindex("@'\n", 0, i) + 3:s.index("\n'@", i)]


def _funcs():
    s = _src()
    # the link count (B-08) the removal functions read, the D62 calls (the real ones: a test
    # calls only the owner read and the removal of one name, on its own folders), then every
    # function above step 1
    links = s[s.index("# v0.181.351 (B-08): how many names"):s.index("# the new password: one line")]
    profiles = "Add-Type -TypeDefinition @'\n" + _csharp(s) + "\n'@\n"
    return s, links + profiles + s[s.index("function Test-Link"):s.index("# 1. no sign-in, no ssh")] + STUBS


def q(p):
    return "'" + str(p).replace("'", "''") + "'"


def _run(shell, tmp_path, body, name="t.ps1"):
    script = tmp_path / name
    script.write_text(HEAD + body, encoding="utf-8")
    return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-File", str(script)], capture_output=True, text=True, timeout=180)


def _junction(link, target):
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("cannot make a junction here: " + r.stdout + r.stderr)


def _stub_lines(out):
    return [ln[5:] for ln in out.splitlines() if ln.startswith("STUB ") and not ln.startswith("STUB owner ")]


def _profiles_setup(users, profiles, extra_keys=()):
    """PowerShell lines: the profiles folder in the registry stand-in, the Win32_UserProfile
    stand-ins, each SID's ProfileList key (and .bak) and ProfileGuid keys."""
    lines = [f"$global:reg[{q(PLK)}] = @{{ ProfilesDirectory = {q(users)} }}"]
    for sid, path, loaded in profiles:
        lines.append(f"$global:profiles += @{{ SID = {q(sid)}; LocalPath = {q(path)}; LoadedCalls = {loaded} }}")
        lines.append(f"$global:folders[{q(sid)}] = {q(path)}")
        lines.append(f"$global:reg[{q(PLK + chr(92) + sid)}] = @{{ ProfileImagePath = {q(path)} }}")
    for k, v in extra_keys:
        lines.append(f"$global:reg[{q(k)}] = {v}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------- text and parsers

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_both_powershells_parse_the_reset(shell):
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "$e=$null; [void][System.Management.Automation.Language.Parser]::"
                        f"ParseFile('{SCRIPT}',[ref]$null,[ref]$e); "
                        "if ($e) { $e | % { $_.Message } }; $e.Count"],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.strip().splitlines()[-1] == "0", r.stdout + r.stderr
    # Windows PowerShell 5.1 reads a file without a BOM as the ANSI code page: ASCII only
    assert SCRIPT.read_bytes().isascii()


def test_the_reset_runs_its_steps_in_order():
    s = _src()
    # B-14 first: before the lock's folder is made in the root, before anything changes
    assert s.index("Assert-FoundryRoot $Root") < s.index("$lockDir = Join-Path") \
        < s.index("$studioOn = Stop-Account $u")
    assert s.index("if ($Account -ieq $LanesUser)") < s.index("Assert-FoundryRoot $Root")
    main = s[s.index("# 1. no sign-in, no ssh"):]
    order = ["$studioOn = Stop-Account $u", "$lanesOn = Stop-Account $lu",
             "Set-LocalUser -SID $sid -Password $sec",
             '"studio password: set for $Account (attempt $attempt)"',
             "Set-LocalUser -SID $lsid -Password $lsec -PasswordNeverExpires $true",
             "Remove-InProfile $rel",
             # v0.181.354 (D62): the Store app registrations, before the profiles
             "@(@($Account, $sid), @($LanesUser, $lsid))", "Remove-AccountAppx $ax[0] $ax[1]",
             "Remove-Profile $Account $sid $adminSid", "Remove-Profile $LanesUser $lsid $adminSid",
             "Remove-AccountTasks @($Account, $LanesUser) @($sid, $lsid) $Root",
             "Remove-AccountBitsJobs @($Account, $LanesUser)",
             "Remove-OwnedLeftovers @{ $sid = $Account; $lsid = $LanesUser }",
             "Remove-RecycleBins @{ $sid = $Account; $lsid = $LanesUser }",
             "Clear-FoundryFolders $Root", "Clear-AutoLogon @($Account, $LanesUser)",
             "New-FreshProfile $Account $sid", "New-FreshProfile $LanesUser $lsid",
             'Set-Mark "SetupDue"', 'Say "profiles reset for $Account and $LanesUser"',
             "# 4. the old owner's lane stores", "# 5. the lane store", "Enable-LocalUser -SID $lsid",
             "the lanes account's client starts after its settings are written again (account-setup)",
             "Enable-LocalUser -SID $sid", '"studio-reset: signed out"']
    at = [main.index(x) for x in order]
    assert at == sorted(at), [x for x, a, b in zip(order, at, sorted(at)) if a != b]
    # the profiles only on a full reset: -StudioOnly keeps Roblox's files removal alone
    three = main[main.index("# 3. Roblox's sign-in"):main.index("# 4. the old owner's")]
    only, full = three.split("} else {", 1)
    assert "if ($StudioOnly) {" in only and "Remove-InProfile" in only and "Remove-Profile" not in only
    assert "Remove-Profile" in full and "New-FreshProfile" in full and "Remove-InProfile" not in full
    assert "Remove-AccountBitsJobs" in full and "Remove-RecycleBins" in full
    # the lanes password: not under -StudioOnly
    lp = main[main.index("# v0.181.353 (D62): the lanes account gets"):main.index("# 3. Roblox's sign-in")]
    assert "if (-not $StudioOnly) {" in lp and "$lsec.AppendChar($lch)" in lp
    assert "RandomNumberGenerator" in lp and "New-Object byte[] 24" in lp
    # a full reset no longer starts the lanes client (account-setup does)
    assert 'Start-ScheduledTask -TaskName "Foundry lanes client"' not in s
    # the "profiles reset" line comes after the mark, before "signed out"
    assert main.index('Set-Mark "SetupDue"') < main.index("profiles reset for") < main.index("signed out")
    # every Add-Type block turns its compiler warnings off (Windows PowerShell 5.1)
    for m in re.finditer(r"Add-Type -TypeDefinition @'\n", s):
        assert s[m.end():].startswith("#pragma warning disable"), s[m.end():m.end() + 40]
    # the header says what D62 resets and what stays
    head = s[:s.index("param(")]
    for x in ("fresh profiles", "ProfileList", "Foundry Studio client", "C:\\ProgramData",
              "What stays: the two accounts and their SIDs", "other drives", "SetupDue",
              "account-setup.ps1"):
        assert x in head, x


def test_no_password_is_ever_written_out():
    s = _src()
    # neither password reaches a Say, a WriteLine or a Write-* cmdlet, nor a cmdlet parameter
    # as text (ConvertTo-SecureString)
    for v in ("$pw", "$lanesPw", "$sec", "$lsec"):
        assert not re.search(r"(Say|WriteLine|Write-\w+|Fail)\s*\(?\s*\"[^\"\n]*" + re.escape(v) + r"\b", s), v
    assert "ConvertTo-SecureString" not in s
    # the lanes password is used only where it is drawn, checked, turned into the SecureString
    # and forgotten
    uses = [ln.strip() for ln in s.splitlines() if "$lanesPw" in ln]
    assert len(uses) == 4, uses
    assert all(("ToBase64String" in u or "-cmatch" in u or "ToCharArray" in u or "$lanesPw = $null" in u)
               for u in uses), uses


# ------------------------------------------------------------------------- B-14: the root

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_root_without_lanes_and_studio_slot_is_refused(tmp_path, shell):
    s = _src()
    fn = s[s.index("function Assert-FoundryRoot"):s.index("# end of Assert-FoundryRoot")]
    root = tmp_path / "Foundry"
    (root / "lanes").mkdir(parents=True)
    body = fn + f"\nAssert-FoundryRoot {q(root)}\nSay 'root ok'\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 1, r.stdout + r.stderr
    assert f"FAIL {root} is not the Foundry root (no lanes or studio-slot folder in it)" in r.stdout
    (root / "studio-slot").mkdir()
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and "root ok" in r.stdout, r.stdout + r.stderr
    # a link in place of either folder is not the root's own
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (root / "lanes").rmdir()
    _junction(root / "lanes", elsewhere)
    r = _run(shell, tmp_path, body)
    assert r.returncode == 1 and "is not the Foundry root" in r.stdout, r.stdout + r.stderr
    # the root itself missing (a wrong --root)
    r = _run(shell, tmp_path, fn + f"\nAssert-FoundryRoot {q(tmp_path / 'nope' / 'studio-slot')}\n")
    assert r.returncode == 1 and "is not the Foundry root" in r.stdout


# ------------------------------------------------------------------------- profile deletion

def _profile_tree(tmp_path):
    users = tmp_path / "Users"
    prof = users / "studio1"
    keep = tmp_path / "elsewhere"
    keep2 = tmp_path / "elsewhere2"
    outside = tmp_path / "outside"
    for d in (keep, keep2, outside):
        d.mkdir(parents=True)
    (keep / "precious.txt").write_text("keep", encoding="utf-8")
    (keep2 / "precious2.txt").write_text("keep2", encoding="utf-8")
    (prof / "AppData" / "Roaming" / "npm-cache").mkdir(parents=True)
    (prof / "AppData" / "Roaming" / "npm-cache" / "x.txt").write_text("x", encoding="utf-8")
    (prof / "AppData" / "Local" / "Roblox" / "Plugins").mkdir(parents=True)
    (prof / "AppData" / "Local" / "Roblox" / "Plugins" / "evil.rbxm").write_text("x", encoding="utf-8")
    (prof / "NTUSER.DAT").write_text("hive", encoding="utf-8")
    _junction(prof / "AppData" / "Local" / "link", keep)              # a link inside
    _junction(prof / "Docs", keep2)                                    # the root's own child
    ro = prof / "AppData" / "Roaming" / "ro.txt"
    ro.write_text("x", encoding="utf-8")
    os.chmod(ro, stat.S_IREAD)                                         # a read-only file
    rod = prof / "AppData" / "rodir"
    rod.mkdir()
    (rod / "in.txt").write_text("x", encoding="utf-8")
    subprocess.run(["attrib", "+R", str(rod)], capture_output=True)    # a read-only folder
    assert os.stat(rod).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    other = outside / "hl-other.txt"
    other.write_text("the other name's content", encoding="utf-8")
    os.link(other, prof / "hl.txt")                                    # a hard link
    return users, prof, keep, keep2, other


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_profile_is_removed_with_links_as_links_then_its_keys(tmp_path, shell):
    s, funcs = _funcs()
    users, prof, keep, keep2, other = _profile_tree(tmp_path)
    other_ro = tmp_path / "outside" / "ro-other.txt"
    other_ro.write_text("read-only, two names", encoding="utf-8")
    os.link(other_ro, prof / "AppData" / "ro-link.txt")
    os.chmod(other_ro, stat.S_IREAD)
    setup = _profiles_setup(users, [(SID_S, prof, 0), (SID_A, users / "admin", 0)], extra_keys=[
        (PLK + "\\" + SID_S + ".bak", "@{}"),
        (PGK + "\\{g-mine}", f"@{{ SidString = {q(SID_S)} }}"),
        (PGK + "\\{g-other}", f"@{{ SidString = {q(SID_L)} }}")])
    body = funcs + setup + f"Remove-Profile 'studio1' {q(SID_S)} {q(SID_A)}\nSay 'done'\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not prof.exists() and f"removed studio1's profile {prof}" in r.stdout
    # links removed as links: their targets and what is in them stay; the hard link's other
    # name keeps its content
    assert (keep / "precious.txt").read_text(encoding="utf-8") == "keep"
    assert (keep2 / "precious2.txt").read_text(encoding="utf-8") == "keep2"
    assert other.read_text(encoding="utf-8") == "the other name's content"
    # the keys only after the folder went; the other SID's ProfileGuid key stays
    stubs = _stub_lines(r.stdout)
    assert f"remove-key {PLK}\\{SID_S} gone=True" in stubs
    assert f"remove-key {PLK}\\{SID_S}.bak gone=True" in stubs
    assert f"remove-key {PGK}\\{{g-mine}} gone=n/a" in stubs
    assert not any("{g-other}" in x for x in stubs) and not any("take-back" in x for x in stubs)
    # the walk first, then Windows' own removal (the folder already gone), then the keys left
    out = r.stdout
    assert out.index("removed studio1's profile") < out.index(f"STUB windows-delete {SID_S} gone=True") \
        < out.index("STUB remove-key")
    # the read-only hard link's name went; its other name is still read-only and unchanged
    assert other_ro.read_text(encoding="utf-8") == "read-only, two names"
    assert os.stat(other_ro).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_profile_never_signed_in_is_fine_and_a_loaded_one_is_waited_for(tmp_path, shell):
    s, funcs = _funcs()
    users = tmp_path / "Users"
    users.mkdir()
    # no Win32_UserProfile: nothing to remove, a stale key still goes
    body = funcs + f"$global:reg[{q(PLK)}] = @{{ ProfilesDirectory = {q(users)} }}\n" \
        f"$global:reg[{q(PLK + chr(92) + SID_L)}] = @{{}}\n" \
        f"Remove-Profile 'lanes1' {q(SID_L)} {q(SID_A)}\nSay 'done'\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and "lanes1 has no profile (it never signed in): nothing to remove" in r.stdout, \
        r.stdout + r.stderr
    assert f"remove-key {PLK}\\{SID_L} gone=n/a" in _stub_lines(r.stdout)
    assert "windows-delete" not in r.stdout                     # no instance: none asked for
    # loaded for the first three reads, then unloaded: waited for, then removed
    prof = users / "lanes1"
    (prof / "AppData").mkdir(parents=True)
    body = funcs + _profiles_setup(users, [(SID_L, prof, 3)]) + \
        f"Remove-Profile 'lanes1' {q(SID_L)} {q(SID_A)}\nSay ('reads ' + $global:cimCalls)\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and not prof.exists(), r.stdout + r.stderr
    # four reads while waiting, one more before Windows' own removal (the instance still there)
    assert int(re.search(r"reads (\d+)", r.stdout).group(1)) == 5
    # loaded all along: refused after the wait, nothing removed
    (prof / "AppData").mkdir(parents=True)
    body = funcs + _profiles_setup(users, [(SID_L, prof, 10 ** 9)]) + \
        f"$ProfileWaitSeconds = 1\nRemove-Profile 'lanes1' {q(SID_L)} {q(SID_A)}\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 1 and "FAIL lanes1's profile is still loaded 1 s after its logoff" in r.stdout, \
        r.stdout + r.stderr
    assert (prof / "AppData").exists() and not _stub_lines(r.stdout)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_profile_outside_the_profiles_folder_or_a_link_is_refused(tmp_path, shell):
    s, funcs = _funcs()
    users = tmp_path / "Users"
    users.mkdir()
    keep = tmp_path / "elsewhere"
    keep.mkdir()
    (keep / "precious.txt").write_text("keep", encoding="utf-8")
    cases = [
        # not directly in the profiles folder
        (tmp_path / "Other" / "studio1", [], "is not a folder directly in the profiles folder"),
        (users / "deep" / "studio1", [], "is not a folder directly in the profiles folder"),
        (Path(str(users) + "\\..\\studio1"), [], "is not a folder directly in the profiles folder"),
        # the administrator's (another SID with the same folder)
        (users / "admin", [(SID_A, users / "admin", 0)], "is also another account's"),
    ]
    (tmp_path / "Other" / "studio1").mkdir(parents=True)
    (users / "admin").mkdir()
    for path, more, want in cases:
        body = funcs + _profiles_setup(users, [(SID_S, path, 0)] + more) + \
            f"Remove-Profile 'studio1' {q(SID_S)} {q(SID_A)}\n"
        r = _run(shell, tmp_path, body)
        assert r.returncode == 1 and want in r.stdout, (path, r.stdout + r.stderr)
        assert not _stub_lines(r.stdout), path                       # no key removed
    assert (tmp_path / "Other" / "studio1").exists() and (users / "admin").exists()
    # the profile folder itself a link: refused, its target kept
    _junction(users / "studio1", keep)
    body = funcs + _profiles_setup(users, [(SID_S, users / "studio1", 0)]) + \
        f"Remove-Profile 'studio1' {q(SID_S)} {q(SID_A)}\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 1 and "is a link: remove it by hand" in r.stdout, r.stdout + r.stderr
    assert (keep / "precious.txt").exists() and not _stub_lines(r.stdout)
    # a SID that is not a local account's: refused before anything
    r = _run(shell, tmp_path, funcs + f"Remove-Profile 'studio1' 'S-1-5-18' {q(SID_A)}\n")
    assert r.returncode == 1 and "is not a local account's SID" in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_file_that_does_not_go_stops_the_reset_and_keeps_the_keys(tmp_path, shell):
    """A file held open without delete sharing stands for one closed to administrators: the
    take-back (stubbed: it throws, no ACL change here) is tried on a file with one name, never on
    a file with another name (B-08: only its folder, which has one name, security B2); the reset
    stops naming it, and the ProfileList key stays (the next try finds the profile again)."""
    s, funcs = _funcs()
    users = tmp_path / "Users"
    prof = users / "studio1"
    other = tmp_path / "other.txt"
    other.write_text("other name", encoding="utf-8")
    for name, took, want in (("held.txt", "held.txt", "no ACL change in a test"),
                             ("hl-held.txt", "", "has 2 names (hard links)")):
        if prof.exists():
            shutil.rmtree(prof)
        prof.mkdir(parents=True)
        target = prof / name
        if took:
            target.write_text("x", encoding="utf-8")
        else:
            os.link(other, target)
        body = funcs + _profiles_setup(users, [(SID_S, prof, 0)]) + \
            f"$h = [IO.File]::Open({q(target)}, 'Open', 'Read', 'None')\n" \
            f"try {{ Remove-Profile 'studio1' {q(SID_S)} {q(SID_A)} }} " \
            "catch { Fail \"could not remove the old profiles ($($_.Exception.Message))\" }\n"
        r = _run(shell, tmp_path, body)
        assert r.returncode == 1 and "FAIL could not remove the old profiles" in r.stdout, r.stdout + r.stderr
        assert want in r.stdout, r.stdout
        stubs = _stub_lines(r.stdout)
        # the take-back: the file itself (one name), else only its folder
        assert [x for x in stubs if x.startswith("take-back")] == [f"take-back \\\\?\\{prof / took}".rstrip("\\")], stubs
        assert not any(x.startswith("remove-key") for x in stubs), stubs
        assert target.exists()
    assert other.read_text(encoding="utf-8") == "other name"


# ------------------------------------------------------------------------- tasks

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_accounts_tasks_go_but_the_installers_two(tmp_path, shell):
    s, funcs = _funcs()
    py, pyw, app = r"C:\Foundry\venv\Scripts\python.exe", r"C:\Foundry\venv\Scripts\pythonw.exe", r"C:\Foundry\app"
    good = [(pyw, "-m foundry_client run --headless", app)]
    tasks = [  # (path, name, principal, actions)
        ("\\", "Foundry lanes client", "$env:COMPUTERNAME\\lanes1", good),                       # kept
        ("\\", "Foundry Studio client", "$env:COMPUTERNAME\\studio1",
         [('"' + py + '"', "-m foundry_client run --headless", app + "\\")]),                   # kept
        ("\\", "Foundry lanes client", ".\\lanes1", good),                                       # kept
        ("\\", "Foundry lanes client", SID_L, good),                                             # kept
        ("\\", "evil", "studio1", good),
        ("\\", "evil2", "$env:COMPUTERNAME\\LANES1", good),
        ("\\sub\\", "evil3", SID_S, good),
        ("\\sub\\", "Foundry lanes client", "lanes1", good),                                     # folder
        ("\\", "Foundry Studio client", "lanes1", good),                                         # account
        ("\\", "Foundry lanes client", "lanes1", [(r"C:\Users\lanes1\python.exe",
                                                   "-m foundry_client run --headless", app)]),   # exe
        ("\\", "Foundry lanes client", "lanes1", [(pyw, "-c evil", app)]),                       # args
        ("\\", "Foundry lanes client", "lanes1", [(pyw, "-m foundry_client run --headless",
                                                   r"C:\Users\lanes1")]),                        # cwd
        ("\\", "Foundry lanes client", "lanes1", good + [(r"C:\Windows\System32\cmd.exe", "/c evil", app)]),
        ("\\", "Foundry Studio client", "studio1", []),                                          # none
        ("\\", "foundry studio client", "studio1", good),                                        # case
        ("\\", "other", "someoneelse", good),
        ("\\", "sys", "SYSTEM", good),
        ("\\", "none", "", good)]
    lines = ""
    for i, (path, name, user, acts) in enumerate(tasks):
        al = ", ".join(f"[pscustomobject]@{{ Execute = {q(e)}; Arguments = {q(ar)}; WorkingDirectory = {q(w)} }}"
                       for e, ar, w in acts)
        lines += (f"$global:tasks += [pscustomobject]@{{ TaskPath = {q(path)}; TaskName = {q(name)}; "
                  f"Principal = [pscustomobject]@{{ UserId = \"{user}\" }}; Actions = @({al}) }}\n")
    body = funcs + lines + \
        f"Remove-AccountTasks @('studio1', 'lanes1') @({q(SID_S)}, {q(SID_L)}) 'C:\\Foundry'\nSay 'done'\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and "done" in r.stdout, r.stdout + r.stderr
    assert _stub_lines(r.stdout) == [
        "unregister \\evil", "unregister \\evil2", "unregister \\sub\\evil3", "unregister \\sub\\Foundry lanes client",
        "unregister \\Foundry Studio client"] + ["unregister \\Foundry lanes client"] * 4 + [
        "unregister \\Foundry Studio client", "unregister \\foundry studio client"]
    assert "studio-reset: removed task \\evil (it ran as studio1)" in r.stdout
    assert r.stdout.count("named as the installer's task, but its folder, account or action is not the "
                          "installer's") == 7


def test_the_kept_tasks_match_the_installers_registration():
    """Test-KeptTask's executable, arguments and folder are the ones install\\slot.ps1 gives
    both tasks (a change there must change the reset too)."""
    ps = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    assert '$venv = Join-Path $Root "venv"' in ps and '$app = Join-Path $Root "app"' in ps
    for name in ("Foundry lanes client", "Foundry Studio client"):
        reg = ps[:ps.index(f'Register-ScheduledTask -TaskName "{name}"')]
        act = reg[reg.rindex("$act = New-ScheduledTaskAction"):]
        assert '-Execute (Join-Path $venv "Scripts\\pythonw.exe")' in act, name
        assert '-Argument "-m foundry_client run --headless" -WorkingDirectory $app' in act, name
    s = _src()
    assert '$KeptTaskArguments = "-m foundry_client run --headless"' in s
    kept = s[s.index("function Test-KeptTask"):s.index("# end of Test-KeptTask")]
    for x in ('"venv\\Scripts\\python.exe"', '"venv\\Scripts\\pythonw.exe"', '[IO.Path]::Combine($R, "app")',
              '[string]$Task.TaskPath -ne "\\"', '$uid -ieq $Sid', '".\\$Name"'):
        assert x in kept, x


# ------------------------------------------------------------------------- leftovers

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_only_what_the_accounts_own_in_the_shared_folders_goes(tmp_path, shell):
    s, funcs = _funcs()
    pub, pd, wt = tmp_path / "Public", tmp_path / "ProgramData", tmp_path / "WinTemp"
    keep, keep2 = tmp_path / "elsewhere", tmp_path / "elsewhere2"
    for d in (pub, pd / "Vendor" / "sub", pd / "OwnedDir" / "inner", wt / "unreadable-dir", keep, keep2):
        d.mkdir(parents=True)
    (keep / "precious.txt").write_text("keep", encoding="utf-8")
    (keep2 / "bad.txt").write_text("keep2", encoding="utf-8")
    files = {pub / "studio-owned.txt": SID_S, pub / "admins.txt": None,
             pd / "Vendor" / "other.txt": None, pd / "Vendor" / "sub" / "lanes-file.txt": SID_L,
             pd / "OwnedDir" / "inner" / "a.txt": None, wt / "unreadable.txt": None,
             wt / "unreadable-dir" / "mine.txt": SID_S}
    for f in files:
        f.write_text("x", encoding="utf-8")
    ro = pd / "Vendor" / "sub" / "ro-owned.txt"
    ro.write_text("x", encoding="utf-8")
    os.chmod(ro, stat.S_IREAD)
    _junction(pd / "linkdir", keep)        # owned by the account: removed as a link
    _junction(pd / "adminlink", keep2)     # another's: never followed
    owners = {pub / "studio-owned.txt": SID_S, pd / "Vendor" / "sub" / "lanes-file.txt": SID_L,
              ro: SID_L, pd / "OwnedDir": SID_S, pd / "linkdir": SID_S,
              wt / "unreadable-dir" / "mine.txt": SID_S, pd / "adminlink" / "bad.txt": SID_S}
    lines = "".join(f"$global:owners[{q(p)}] = {q(v)}\n" for p, v in owners.items())
    lines += f"$global:unreadable = @({q(wt / 'unreadable.txt')}, {q(wt / 'unreadable-dir')})\n"
    lines += f"$LeftoverRoots = @({q(pub)}, {q(pd)}, {q(wt)}, {q(tmp_path / 'missing')})\n"
    body = funcs + lines + \
        f"Remove-OwnedLeftovers @{{ {q(SID_S)} = 'studio1'; {q(SID_L)} = 'lanes1' }}\nSay 'done'\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and "done" in r.stdout, r.stdout + r.stderr
    gone = [pub / "studio-owned.txt", pd / "Vendor" / "sub" / "lanes-file.txt", ro, pd / "OwnedDir",
            pd / "linkdir"]
    stay = [pub / "admins.txt", pd / "Vendor" / "other.txt", pd / "Vendor" / "sub", wt / "unreadable.txt",
            wt / "unreadable-dir" / "mine.txt", pd / "adminlink", keep / "precious.txt", keep2 / "bad.txt"]
    assert [p for p in gone if os.path.lexists(p)] == []
    assert [p for p in stay if not os.path.lexists(p)] == []
    assert f"removed {pd / 'OwnedDir'} (studio1 owned it)" in r.stdout
    assert "skipped 2 items that could not be read" in r.stdout
    read = [ln[len("STUB owner "):] for ln in r.stdout.splitlines() if ln.startswith("STUB owner ")]
    # an owned folder goes whole (nothing in it read); a link is never followed; a folder that
    # could not be read is not walked into
    assert str(pd / "OwnedDir") in read and not any(x.startswith(str(pd / "OwnedDir") + "\\") for x in read)
    assert str(pd / "adminlink") in read and not any(x.startswith(str(pd / "adminlink") + "\\") for x in read)
    assert not any(x.startswith(str(wt / "unreadable-dir") + "\\") for x in read)
    assert str(pd / "Vendor" / "sub" / "lanes-file.txt") in read                 # walked into
    # a removal that fails stops the reset, naming the item
    held = pub / "held.txt"
    held.write_text("x", encoding="utf-8")
    body = funcs + f"$global:owners[{q(held)}] = {q(SID_S)}\n$LeftoverRoots = @({q(pub)})\n" \
        f"$h = [IO.File]::Open({q(held)}, 'Open', 'Read', 'None')\n" \
        f"Remove-OwnedLeftovers @{{ {q(SID_S)} = 'studio1' }}\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 1 and f"FAIL could not remove {held}, which studio1 owns" in r.stdout, \
        r.stdout + r.stderr


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_real_owner_read_never_follows_a_link(tmp_path, shell):
    """The script's own Add-Type block (owner read and CreateProfile's declaration; nothing
    here calls CreateProfile): a file's owner is this test's account's, a junction's own owner
    is read (its target is in another folder), a missing item reads as null."""
    s = _src()
    src = _csharp(s)
    assert src.startswith("#pragma warning disable")
    f = tmp_path / "f.txt"
    f.write_text("x", encoding="utf-8")
    target = tmp_path / "target"
    target.mkdir()
    _junction(tmp_path / "j", target)
    body = ("Add-Type -TypeDefinition @'\n" + src + "\n'@\n"
            f"$me = [Security.Principal.WindowsIdentity]::GetCurrent()\n"
            f"$want = (Get-Acl -LiteralPath {q(f)}).GetOwner([Security.Principal.SecurityIdentifier]).Value\n"
            f"Say ('file ' + ([FoundryResetProfiles]::Owner({q(f)}) -eq $want) + ' ' + ($want -match '^S-1-'))\n"
            f"Say ('link ' + ([FoundryResetProfiles]::Owner({q(tmp_path / 'j')}) -match '^S-1-'))\n"
            f"Say ('missing ' + ($null -eq [FoundryResetProfiles]::Owner({q(tmp_path / 'nope')})))\n")
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "file True True" in r.stdout and "link True" in r.stdout and "missing True" in r.stdout


# ------------------------------------------------------------------------- Foundry folders

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_foundry_folders_are_emptied_but_their_keep_files(tmp_path, shell):
    s, funcs = _funcs()
    root = tmp_path / "Foundry"
    sec, lane = root / "secrets", root / "secrets" / "lane"
    state, relay = root / "studio-slot" / "state", root / "studio-slot" / "relay"
    keep = tmp_path / "elsewhere"
    for d in (lane, sec / "sub", relay / ".foundry-keep", keep):
        d.mkdir(parents=True)
    (keep / "precious.txt").write_text("keep", encoding="utf-8")
    state.mkdir(parents=True)
    (state / "relay.json").write_text("x", encoding="utf-8")
    (state / ".foundry-keep").write_text("", encoding="utf-8")
    for f in (sec / "foundry_key.txt", sec / ".foundry-keep", sec / "sub" / "x", lane / "client-secrets.json",
              relay / "token"):
        f.write_text("x", encoding="utf-8")
    # the installer's keep file in secrets\lane (v0.181.353) stays as it is
    (lane / ".foundry-keep").write_text("installer", encoding="utf-8")
    _junction(lane / "link", keep)
    body = funcs + f"Clear-FoundryFolders {q(root)}\nSay 'done'\n"     # no rokit folder: skipped
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and "done" in r.stdout, r.stdout + r.stderr
    assert sorted(p.name for p in sec.iterdir()) == [".foundry-keep", "lane"]
    assert sorted(p.name for p in lane.iterdir()) == [".foundry-keep"]
    assert (lane / ".foundry-keep").read_text(encoding="utf-8") == "installer"
    assert sorted(p.name for p in state.iterdir()) == [".foundry-keep"]
    assert list(relay.iterdir()) == []          # a folder named .foundry-keep is no keep file
    assert (keep / "precious.txt").read_text(encoding="utf-8") == "keep"
    # the Rokit home too; a folder that is a link stops the reset (its target kept)
    rokit = root / "studio-slot" / "rokit"
    (rokit / "bin").mkdir(parents=True)
    (rokit / "bin" / "rojo.exe").write_text("x", encoding="utf-8")
    state.rename(tmp_path / "state-was")
    _junction(state, keep)
    r = _run(shell, tmp_path, body)
    assert r.returncode == 1 and f"FAIL {state} is a link" in r.stdout, r.stdout + r.stderr
    assert (keep / "precious.txt").exists()
    (state).rmdir()
    state.mkdir()
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and list(rokit.iterdir()) == [], r.stdout + r.stderr


# ------------------------------------------------------------------------- auto-logon

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_auto_logon_as_either_account_is_turned_off(tmp_path, shell):
    s, funcs = _funcs()
    for user, hit in (("studio1", True), ("$env:COMPUTERNAME\\LANES1", True), ("victor", False), ("", False)):
        body = funcs + f"$global:reg[{q(WLK)}] = @{{ DefaultUserName = \"{user}\"; DefaultPassword = 'p' }}\n" \
            "Clear-AutoLogon @('studio1', 'lanes1')\nSay 'done'\n"
        r = _run(shell, tmp_path, body)
        assert r.returncode == 0, r.stdout + r.stderr
        want = [f"remove-value {WLK} DefaultPassword", f"set-value {WLK} AutoAdminLogon=0 String"] if hit else []
        assert _stub_lines(r.stdout) == want, (user, r.stdout)
        assert ("turned off Windows auto-logon" in r.stdout) is hit


# ------------------------------------------------------------------------- step 3, in order

def _step3(s):
    return s[s.index("# 3. Roblox's sign-in"):s.index("# 4. the old owner's lane stores")]


def _full_slot(tmp_path):
    users = tmp_path / "Users"
    root = tmp_path / "Foundry"
    for d in (users / "studio1" / "AppData", users / "lanes1" / ".ssh", root / "lanes", root / "secrets",
              root / "studio-slot" / "state", tmp_path / "Public"):
        d.mkdir(parents=True)
    (root / "secrets" / "old.txt").write_text("x", encoding="utf-8")
    (users / "lanes1" / ".ssh" / "authorized_keys").write_text("x", encoding="utf-8")
    (tmp_path / "Public" / "left.txt").write_text("x", encoding="utf-8")
    (tmp_path / "D" / "$Recycle.Bin" / SID_L).mkdir(parents=True)
    setup = _profiles_setup(users, [(SID_S, users / "studio1", 0), (SID_L, users / "lanes1", 0)]) + \
        f"$global:reg[{q(WLK)}] = @{{ DefaultUserName = 'studio1' }}\n" \
        f"$global:owners[{q(tmp_path / 'Public' / 'left.txt')}] = {q(SID_L)}\n" \
        f"$LeftoverRoots = @({q(tmp_path / 'Public')})\n" \
        "$global:tasks += [pscustomobject]@{ TaskPath = '\\'; TaskName = 'evil'; " \
        "Principal = [pscustomobject]@{ UserId = 'lanes1' } }\n" \
        f"$RecycleDrives = @({q(tmp_path / 'D')})\n" \
        f"$StudioOnly = $false\n$Account = 'studio1'\n$LanesUser = 'lanes1'\n$sid = {q(SID_S)}\n" \
        f"$lsid = {q(SID_L)}\n$Root = {q(root)}\n$me = [Security.Principal.WindowsIdentity]::GetCurrent()\n"
    return users, root, setup


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_full_reset_makes_fresh_profiles_in_order(tmp_path, shell):
    s, funcs = _funcs()
    users, root, setup = _full_slot(tmp_path)
    r = _run(shell, tmp_path, funcs + setup + _step3(s))
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    seq = [f"removed studio1's profile {users / 'studio1'}", f"STUB windows-delete {SID_S} gone=True",
           f"STUB remove-key {PLK}\\{SID_S} gone=True",
           f"removed lanes1's profile {users / 'lanes1'}", f"STUB windows-delete {SID_L} gone=True",
           f"STUB remove-key {PLK}\\{SID_L} gone=True",
           "STUB unregister \\evil", "STUB task-start Foundry reset bits ", "STUB task-unregister Foundry reset bits ",
           "removed the accounts' BITS jobs (as SYSTEM)",
           f"removed {tmp_path / 'Public' / 'left.txt'} (lanes1 owned it)",
           f"removed lanes1's recycle bin {tmp_path / 'D' / '$Recycle.Bin' / SID_L}",
           f"removed {root / 'secrets' / 'old.txt'}", f"STUB set-value {WLK} AutoAdminLogon=0 String",
           f"STUB create-profile studio1 {SID_S}", "made a fresh profile for studio1 (C:\\Users\\studio1)",
           f"STUB create-profile lanes1 {SID_L}", "STUB set-mark SetupDue",
           "studio-reset: profiles reset for studio1 and lanes1"]
    at = [out.index(x) for x in seq]
    assert at == sorted(at), [x for x, a, b in zip(seq, at, sorted(at)) if a != b]
    assert not (users / "studio1").exists() and not (users / "lanes1").exists()
    assert out.strip().splitlines()[-1] == "studio-reset: profiles reset for studio1 and lanes1"
    assert "take-back" not in out


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_failed_create_profile_marks_nothing(tmp_path, shell):
    s, funcs = _funcs()
    users, root, setup = _full_slot(tmp_path)
    r = _run(shell, tmp_path, funcs + setup + "$global:createHr = -2147024713\n" + _step3(s))
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL could not make a fresh profile for studio1 (CreateProfile 0x800700B7)" in r.stdout
    assert "set-mark" not in r.stdout and "profiles reset for" not in r.stdout
    assert f"create-profile lanes1" not in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_studio_only_reset_touches_no_profile(tmp_path, shell):
    s, funcs = _funcs()
    users, root, setup = _full_slot(tmp_path)
    ls = users / "studio1" / "AppData" / "Local" / "Roblox" / "LocalStorage"
    ls.mkdir(parents=True)
    (ls / "RobloxCookies.dat").write_text("x", encoding="utf-8")
    body = funcs + setup + f"$StudioOnly = $true\n$profDir = {q(users / 'studio1')}\n" + _step3(s)
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not ls.exists() and (users / "studio1" / "AppData").exists() and (users / "lanes1" / ".ssh").exists()
    assert _stub_lines(r.stdout) == [] and "profiles reset" not in r.stdout
    assert (root / "secrets" / "old.txt").exists() and (tmp_path / "Public" / "left.txt").exists()
    assert (tmp_path / "D" / "$Recycle.Bin" / SID_L).exists()          # nor a recycle bin


# ------------------------------------------------------------------------- the lanes password

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_lanes_account_gets_a_new_password_never_shown(tmp_path, shell):
    s = _src()
    block = s[s.index("# v0.181.353 (D62): the lanes account gets"):s.index("# 3. Roblox's sign-in")]
    seen = tmp_path / "seen.txt"
    stub = ("function Set-LocalUser($SID, $Password, $PasswordNeverExpires) {\n"
            "    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Password)\n"
            "    try { $v = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b) }\n"
            "    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }\n"
            f"    [IO.File]::WriteAllText({q(seen)}, \"$SID|$PasswordNeverExpires|$v|$($Password.IsReadOnly())\")\n"
            "}\n")
    first = ""
    for only in (False, True):
        if seen.exists():
            first = seen.read_text(encoding="utf-8")
            seen.unlink()
        body = stub + f"$StudioOnly = ${str(only).lower()}\n$LanesUser = 'lanes1'\n$lsid = {q(SID_L)}\n" + block
        r = _run(shell, tmp_path, body)
        assert r.returncode == 0, r.stdout + r.stderr
        if only:
            assert not seen.exists() and r.stdout == ""
            continue
        sid, never, pw, ro = seen.read_text(encoding="utf-8").split("|")
        assert sid == SID_L and never == "True" and ro == "True"
        # 24 bytes, base64url without '=': 32 characters, every kind Windows asks for
        assert re.fullmatch(r"[A-Za-z0-9_-]{32}", pw) and re.search("[A-Z]", pw) \
            and re.search("[a-z]", pw) and re.search("[0-9]", pw), pw
        assert pw not in r.stdout + r.stderr
        assert "set a new password for lanes1 (never shown" in r.stdout
    # two runs draw two passwords
    assert first
    r = _run(shell, tmp_path, stub + f"$StudioOnly = $false\n$LanesUser = 'lanes1'\n$lsid = {q(SID_L)}\n" + block)
    assert r.returncode == 0 and seen.read_text(encoding="utf-8") != first


# ------------------------------------------------------------------------- review fixes

def _bits_run(shell, tmp_path, funcs, extra=""):
    return _run(shell, tmp_path, funcs + extra + "Remove-AccountBitsJobs @('studio1', 'lanes1')\nSay 'done'\n")


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_bits_jobs_go_through_a_one_shot_system_task(tmp_path, shell):
    s, funcs = _funcs()
    # queued, running, then done with 0: waited for, then removed
    r = _bits_run(shell, tmp_path, funcs,
                  "$global:taskStates = @('Queued', 'Running', 'Ready')\n$global:taskResults = @(267011, 267009, 0)\n")
    assert r.returncode == 0 and "removed the accounts' BITS jobs (as SYSTEM)" in r.stdout, r.stdout + r.stderr
    st = _stub_lines(r.stdout)
    reg = [x for x in st if x.startswith("task-register ")]
    assert len(reg) == 1
    name, exe, user, logon, level, args = reg[0][len("task-register "):].split("|")
    assert re.fullmatch(r"Foundry reset bits [0-9a-f]{8}", name), name
    assert exe.lower() == os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                                       r"System32\WindowsPowerShell\v1.0\powershell.exe").lower()
    assert (user, logon, level) == ("S-1-5-18", "ServiceAccount", "Highest")
    m = re.fullmatch(r"-NoProfile -NonInteractive -EncodedCommand ([A-Za-z0-9+/=]+)", args)
    assert m, args
    import base64
    cmd = base64.b64decode(m.group(1)).decode("utf-16-le")
    assert "@('studio1', 'lanes1')" in cmd and "Get-BitsTransfer -AllUsers" in cmd and "exit 0" in cmd
    assert st == [reg[0], f"task-start {name}", "task-state Queued", "task-state Running", "task-state Ready",
                  f"task-unregister {name}"]
    # any end but 0, no end in time, a task that does not start or register: the reset stops,
    # the task removed in every case
    for extra, want in (("$global:taskResults = @(1)\n", "the SYSTEM task ended with 1"),
                        ("$global:taskResults = @(2147942402)\n", "the SYSTEM task ended with 2147942402"),
                        ("$global:taskStates = @('Running')\n$global:taskResults = @(267009)\n$BitsWaitSeconds = 1\n",
                         "did not finish in 1 s"),
                        ("$global:taskStates = @('Ready')\n$global:taskResults = @(267011)\n$BitsWaitSeconds = 1\n",
                         "did not finish in 1 s"),
                        ("$global:taskStartFails = $true\n", "could not start the task that removes the accounts' BITS jobs (cannot start)"),
                        ("$global:taskRegisterFails = $true\n", "could not start the task that removes the accounts' BITS jobs (access denied)")):
        r = _bits_run(shell, tmp_path, funcs, extra)
        assert r.returncode == 1 and want in r.stdout, (extra, r.stdout + r.stderr)
        assert "task-unregister Foundry reset bits " in r.stdout and "done" not in r.stdout, (extra, r.stdout)
    # only checked account names go into the command
    r = _run(shell, tmp_path, funcs + "Remove-AccountBitsJobs @(\"stu'dio1\", 'lanes1')\n")
    assert r.returncode == 1 and "is not a local account name" in r.stdout and "task-register" not in r.stdout



@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_system_tasks_command_removes_only_the_accounts_jobs(tmp_path, shell):
    """The command itself (decoded from what the task gets), with the BITS cmdlets replaced."""
    s, funcs = _funcs()
    r = _bits_run(shell, tmp_path, funcs)
    args = [x for x in _stub_lines(r.stdout) if x.startswith("task-register ")][0].split("|")[-1]
    import base64
    cmd = base64.b64decode(args.split()[-1]).decode("utf-16-le")
    jobs = [("j-studio", "$env:COMPUTERNAME\\studio1"), ("j-lanes", "$env:COMPUTERNAME\\LANES1"),
            ("j-victor", "$env:COMPUTERNAME\\victor"), ("j-system", "NT AUTHORITY\\SYSTEM"),
            ("j-bare", "studio1"), ("j-other-pc", "OTHERPC\\studio1"), ("j-none", "")]
    fake = "function Import-Module { }\n$global:readFails = $false\n$global:failName = ''\n" + "".join(
        f"$global:jobs += @([pscustomobject]@{{ DisplayName = {q(n)}; OwnerAccount = \"{o}\" }})\n" for n, o in jobs) + \
        "function Get-BitsTransfer([switch]$AllUsers) {\n" \
        "    if (-not $AllUsers) { throw 'only this account' }\n" \
        "    if ($global:readFails) { throw '0x800704DD' }\n    return $global:jobs\n}\n" \
        "function Remove-BitsTransfer($BitsJob) {\n" \
        "    if ($BitsJob.DisplayName -eq $global:failName) { throw 'busy' }\n" \
        "    [Console]::Out.WriteLine('removed ' + $BitsJob.DisplayName)\n}\n"
    for extra, rc, removed in (("", 0, ["j-studio", "j-lanes"]),
                               ("$global:readFails = $true\n", 1, []),
                               ("$global:failName = 'j-lanes'\n", 1, ["j-studio"])):
        script = tmp_path / "cmd.ps1"
        script.write_text("$global:jobs = @()\n" + fake + extra + cmd, encoding="utf-8")
        r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == rc, (extra, r.stdout + r.stderr)
        assert [ln[len("removed "):] for ln in r.stdout.splitlines() if ln.startswith("removed ")] == removed


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_read_only_name_of_a_file_with_two_names_goes_alone(tmp_path, shell):
    """The real removal of one name (FileDispositionInfoEx, POSIX semantics, read-only
    ignored): the name goes; the other name keeps its content, its read-only attribute and its
    times; nothing is taken back."""
    s, funcs = _funcs()
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("two names", encoding="utf-8")
    os.link(a, b)
    os.chmod(a, stat.S_IREAD)
    before = os.stat(a)
    assert before.st_nlink == 2 and before.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    r = _run(shell, tmp_path, funcs + f"Remove-One (New-Object IO.FileInfo (Long {q(b)}))\nSay 'done'\n")
    assert r.returncode == 0 and "done" in r.stdout, r.stdout + r.stderr
    assert not b.exists() and "take-back" not in r.stdout
    after = os.stat(a)
    assert a.read_text(encoding="utf-8") == "two names" and after.st_nlink == 1
    assert after.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    assert after.st_mtime_ns == before.st_mtime_ns
    os.chmod(a, stat.S_IWRITE | stat.S_IREAD)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_accounts_recycle_bins_go_on_every_drive(tmp_path, shell):
    s, funcs = _funcs()
    d1, d2, d3 = tmp_path / "D1", tmp_path / "D2", tmp_path / "D3"
    keep, keep2 = tmp_path / "elsewhere", tmp_path / "elsewhere2"
    for d in (d1 / "$Recycle.Bin" / SID_S / "$RABC", d1 / "$Recycle.Bin" / "S-1-5-21-9-9-9-1500", d2,
              d3 / "$Recycle.Bin", keep, keep2):
        d.mkdir(parents=True)
    (keep / "precious.txt").write_text("keep", encoding="utf-8")
    (keep2 / "precious2.txt").write_text("keep2", encoding="utf-8")
    (d1 / "$Recycle.Bin" / SID_S / "$IABC.txt").write_text("x", encoding="utf-8")
    _junction(d1 / "$Recycle.Bin" / SID_S / "$RLINK", keep)             # a link inside
    _junction(d1 / "$Recycle.Bin" / SID_L, keep2)                       # the bin itself a link
    body = funcs + f"$RecycleDrives = @({q(d1)}, {q(d2)}, {q(d3)})\n" \
        f"Remove-RecycleBins @{{ {q(SID_S)} = 'studio1'; {q(SID_L)} = 'lanes1' }}\nSay 'done'\n"
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and "done" in r.stdout, r.stdout + r.stderr
    assert sorted(p.name for p in (d1 / "$Recycle.Bin").iterdir()) == ["S-1-5-21-9-9-9-1500"]
    assert (keep / "precious.txt").exists() and (keep2 / "precious2.txt").exists()
    assert f"removed studio1's recycle bin {d1 / '$Recycle.Bin' / SID_S}" in r.stdout
    assert f"removed lanes1's recycle bin {d1 / '$Recycle.Bin' / SID_L}" in r.stdout
    # $Recycle.Bin itself a link (on a drive without a bin): removed as a link, never followed,
    # and the other drives still done
    (d2 / "target" / SID_S).mkdir(parents=True)
    _junction(d2 / "$Recycle.Bin", d2 / "target")
    (d3 / "$Recycle.Bin" / SID_L).mkdir()
    r = _run(shell, tmp_path, body)
    assert r.returncode == 0 and f"removed the link {d2 / '$Recycle.Bin'}" in r.stdout, r.stdout + r.stderr
    assert not os.path.lexists(d2 / "$Recycle.Bin") and (d2 / "target" / SID_S).exists()
    assert not (d3 / "$Recycle.Bin" / SID_L).exists()


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_bak_keys_profile_folder_goes_with_the_same_checks(tmp_path, shell):
    s, funcs = _funcs()
    users = tmp_path / "Users"
    prof, old = users / "studio1", users / "studio1.SLOT"
    (prof / "AppData").mkdir(parents=True)
    (old / "AppData" / "Roaming").mkdir(parents=True)
    (old / "AppData" / "Roaming" / "x.txt").write_text("x", encoding="utf-8")
    bak = PLK + "\\" + SID_S + ".bak"
    for path, ok in ((old, True), (tmp_path / "Other" / "studio1.SLOT", False), (users / "admin", False)):
        path.mkdir(parents=True, exist_ok=True)
        body = funcs + _profiles_setup(users, [(SID_S, prof, 0), (SID_A, users / "admin", 0)], extra_keys=[
            (bak, f"@{{ ProfileImagePath = {q(path)} }}")]) + \
            f"Remove-Profile 'studio1' {q(SID_S)} {q(SID_A)}\nSay 'done'\n"
        r = _run(shell, tmp_path, body)
        if ok:
            assert r.returncode == 0 and not old.exists(), r.stdout + r.stderr
            assert f"removed studio1's old profile (ProfileList .bak) {old}" in r.stdout
            # read before its key goes; both folders gone before Windows' removal and the keys
            out = r.stdout
            assert out.index(f"old profile (ProfileList .bak) {old}") < out.index("STUB windows-delete") \
                < out.index(f"STUB remove-key {bak}")
        else:
            assert r.returncode == 1, (path, r.stdout + r.stderr)
            assert ("is not a folder directly in the profiles folder" in r.stdout
                    or "is also another account's" in r.stdout), r.stdout
            assert path.exists() and "remove-key" not in r.stdout and "windows-delete" not in r.stdout
        (prof / "AppData").mkdir(parents=True, exist_ok=True)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_windows_own_removal_failing_is_a_warning_while_folder_and_keys_go(tmp_path, shell):
    s, funcs = _funcs()
    users = tmp_path / "Users"
    prof = users / "studio1"
    (prof / "AppData").mkdir(parents=True)
    call = f"Remove-Profile 'studio1' {q(SID_S)} {q(SID_A)}\nSay 'done'\n"
    r = _run(shell, tmp_path, funcs + _profiles_setup(users, [(SID_S, prof, 0)]) +
             "$global:winDeleteFails = $true\n" + call)
    assert r.returncode == 0 and "done" in r.stdout, r.stdout + r.stderr
    assert "studio-reset: warning: Windows could not remove studio1's profile entry (the profile is in use)" \
        in r.stdout
    assert not prof.exists() and f"STUB remove-key {PLK}\\{SID_S} gone=True" in r.stdout
    # the keys still there afterwards: the reset stops
    (prof / "AppData").mkdir(parents=True)
    r = _run(shell, tmp_path, funcs + _profiles_setup(users, [(SID_S, prof, 0)]) +
             "$global:winDeleteFails = $true\n$global:keepKeys = $true\n" + call)
    assert r.returncode == 1 and f"FAIL studio1's profile key {PLK}\\{SID_S} is still there" in r.stdout, \
        r.stdout + r.stderr


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_name_its_folder_blocks_is_removed_after_the_folder_is_taken_back(tmp_path, shell):
    """Security B2: a name of a file with two names that does not go (here: that name held open
    without delete sharing stands for a folder denying administrators the removal; no ACL
    changes here) -> its folder (one name) is taken back (stand-in: records the path and lets
    the handle go), then one more removal of that name; the other name stays as it is."""
    s, funcs = _funcs()
    d = tmp_path / "blocked"
    d.mkdir()
    a, b = tmp_path / "a.txt", d / "b.txt"
    a.write_text("two names", encoding="utf-8")
    rec = ("function Remove-NameOnly([string]$p) { $e = [FoundryResetProfiles]::DeleteName($p); Rec \"name-only $e\"; return $e }\n"
           f"$h = [IO.File]::Open({q(b)}, 'Open', 'Read', 'None')\n")
    for lets_go, rc in ((True, 0), (False, 1)):
        if not b.exists():
            os.link(a, b)
        take = "function Open-ForAdmin([string]$p) { Rec \"take-back $(Short $p)\"; " + \
            ("$h.Close() }\n" if lets_go else "}\n")
        r = _run(shell, tmp_path, funcs + rec + take +
                 f"try {{ Remove-One (New-Object IO.FileInfo (Long {q(b)})) }} catch {{ Fail $_.Exception.Message }}\n"
                 "$h.Close()\nSay 'done'\n")
        assert r.returncode == rc, r.stdout + r.stderr
        st = _stub_lines(r.stdout)
        assert st[0].startswith("name-only ") and st[0] != "name-only 0"      # blocked: an error
        assert st[1] == f"take-back {d}" and st[2].startswith("name-only "), st
        if lets_go:
            assert st[2] == "name-only 0" and not b.exists() and len(st) == 3
        else:
            assert st[2] != "name-only 0" and b.exists() and "has 2 names (hard links)" in r.stdout
    assert a.read_text(encoding="utf-8") == "two names"
