"""v0.181.351 (Windows slot hardening, the installer's part): install/slot.ps1,
install/slot-keys-win.py, contrib/studio-slot/windows/account-check.ps1 and the docs.

Nothing here runs the installer, account-check.ps1 or any slot script against this PC (no
account, ACL or sshd change). The checks are on the text, both PowerShell parsers (pwsh and
Windows PowerShell 5.1), and the installer's embedded Python helper run against a stand-in
router on 127.0.0.1 (its lanes-key and ready answers).

- sshd (C-1, A-M3): a managed block at the very top of sshd_config, before any Match:
  AllowUsers "<admin>" "<lanes>", PasswordAuthentication no, ChallengeResponseAuthentication no
  (review: KbdInteractiveAuthentication is unknown before OpenSSH 8.7); names lower case, checked
  and quoted; sshd -t, then on every run sshd -T -C user=<account> for both accounts (no
  password, no keyboard-interactive, no other account; -T failing stops it); put back when this
  run changed the file.
- Review: the router's ssh_user (the account the coordinator logs in as) must be the account
  running the installer, and its settings.lanes_user (when set) -LanesUser, checked right after
  the enrolment, before anything else changes; an answer without ssh_user stops it.
- Review: no file with more than one name (a hard link) under a folder another account writes in,
  before any recursive icacls there (a real hard link in tmp_path, both PowerShells); a
  `.foundry-keep` file the account cannot remove keeps each of its folders from being empty.
- Review: account-check.ps1 also reads Hyper-V Administrators and Storage Replica
  Administrators, and the account's and its groups' rights through the LSA; the installer takes
  exactly one line from it; a slot key an earlier release let the lanes account read is named at
  the end of the run.
- account-check.ps1 -User <name> (A-L8): one line, standard / admin: <group> / unknown: <reason>,
  exit 0 / 3 / 4; the six privileged groups by SID; ADSI, then Get-LocalGroupMember; no change.
  The installer refuses -LanesUser and -StudioUser unless "standard" (its own copy, kept equal
  to the file), and copies the file into C:\\Foundry\\bin.
- The lanes account no longer reads slot-key.txt; it gets lanes-key.txt (POST
  /v1/foundry/secrets/lanes-key with the slot key, after a ready the router took), written as
  the slot key is (staged in an admin-only folder, owner administrators, nothing inherited).
- The relay, lanes, work and state folders: the link check right before, /L, no DELETE or
  WRITE_DAC on the folder itself, Modify below by inheritance only.
- The router's release, project, game and fingerprint checked before any use.
- pip and npm at exact versions; --ignore-scripts for Kilo only (OpenCode needs its script).
- The admin's pulls go to C:\\Foundry\\studio-slot\\admin-secrets (admin only).
"""
from __future__ import annotations

import http.server
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WIN = ROOT / "contrib" / "studio-slot" / "windows"
AC = WIN / "account-check.ps1"
PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]


def _ps() -> str:
    return (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")


def _ac() -> str:
    return AC.read_text(encoding="utf-8")


def _fn(ps: str, name: str) -> str:
    a = ps.index(f"function {name}(")
    b = ps.index("\nfunction ", a + 1)
    return ps[a:b]


# ------------------------------------------------------------------------- account-check.ps1

def test_account_check_prints_one_verdict_and_changes_nothing():
    t = _ac()
    raw = AC.read_bytes()
    assert b"\r" not in raw and all(c < 128 for c in raw)
    assert re.search(r"^param\(\[string\]\$User = \"\"\)$", t, re.M)
    # the six privileged groups, by SID
    for sid in ("S-1-5-32-544", "S-1-5-32-547", "S-1-5-32-548", "S-1-5-32-549", "S-1-5-32-550",
                "S-1-5-32-551"):
        assert f'"{sid}"' in t, sid
    # ADSI first, Get-LocalGroupMember when it fails
    loop = t[t.index("foreach ($gsid in $groups)"):]
    assert loop.index("Get-AdsiMembers $gname") < loop.index("Get-CmdletMembers $gsid")
    assert '[ADSI]"WinNT://./$GroupName,group"' in t and "Get-LocalGroupMember -SID $GroupSid" in t
    # the three verdicts and their exit codes; one line, control characters stripped
    assert 'Out-Verdict "standard" 0' in t
    assert 'Out-Verdict "admin: $gname" 3' in t
    assert 'Out-Verdict "unknown: $doubt" 4' in t
    assert 'Out-Verdict "unknown: disabled" 4' in t
    assert "[Console]::Out.WriteLine($clean)" in t and "exit $Code" in t
    assert "-replace '[\\x00-\\x1f\\x7f]', ' '" in t
    assert t.count("Write-Host") == 0 and t.count("Write-Output") == 0
    # a group, a well-known group or an unresolved member: unknown (its group named)
    assert '$doubt = "$gname holds $mname"' in t
    assert '$doubt = "$gname holds $msid (cannot be resolved)"' in t
    assert "-match '^User$'" in t and 'StartsWith("S-1-5-21-")' in t
    # the account itself found in a group wins over a doubt found before it
    m = t[t.index("foreach ($m in $members)"):]
    assert m.index('Out-Verdict "admin: $gname" 3') < m.index("if ($doubt) { continue }")
    # local and enabled
    assert "Get-LocalUser -Name $User" in t and "ADS_UF_ACCOUNTDISABLE" in t
    assert "is not a local account of this PC" in t
    # read only: no account, group or ACL change, no secret
    for bad in ("Set-LocalUser", "Add-LocalGroupMember", "Remove-LocalGroupMember", "Disable-LocalUser",
                "Enable-LocalUser", "icacls", "Set-Acl", "net user", "net localgroup", "SetPassword",
                "Invoke-WebRequest", "Start-Process"):
        assert bad not in t, bad
    # no try at column 0 (the installer embeds this file; its own text tests look for one)
    assert "\ntry {" not in t


def test_the_installer_carries_the_same_account_check_and_installs_the_file():
    ps = _ps()
    m = re.search(r"\$AccountCheckPs1 = @'\n(.*?)\n'@\n", ps, re.S)
    assert m, "no embedded account-check.ps1"
    assert m.group(1) == _ac().rstrip("\n"), "install/slot.ps1's copy differs from account-check.ps1"
    # defined before the accounts are checked
    assert ps.index("$AccountCheckPs1 = @'") < ps.index("if ($StudioUser) { $studio = Get-StudioAccount $StudioUser }")
    # the release's own file goes to C:\Foundry\bin with the other scripts
    assert ('Copy-Item -Force (Join-Path $app "contrib\\studio-slot\\windows\\account-check.ps1") '
            '(Join-Path $bin "account-check.ps1")') in ps


def test_the_installer_refuses_anything_but_a_standard_account():
    ps = _ps()
    t = _fn(ps, "Test-StandardAccount")
    # Windows PowerShell by its full path, no profile, in a private folder of this run
    assert 'Join-Path $env:SystemRoot "System32\\WindowsPowerShell\\v1.0\\powershell.exe"' in t
    assert "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File $f -User $Name" in t
    assert "Lock-Folder $dir" in t and "Remove-Item -LiteralPath $dir -Recurse -Force" in t
    assert "[IO.File]::WriteAllText($f, $AccountCheckPs1, $Utf8)" in t
    # the exit code and the line must agree; anything else is unknown
    assert 'if ($rc -eq 0 -and $line -eq "standard") { return "standard" }' in t
    assert "if ($rc -eq 3 -and $line -match '^admin: .+') { return $line }" in t
    assert 'return "unknown: account-check.ps1 answered' in t
    g = _fn(ps, "Get-StudioAccount")
    assert "$verdict = Test-StandardAccount $Name" in g
    assert re.search(r'if \(\$verdict -ne "standard"\) \{ Die ', g)
    # the old direct-membership read is gone (it missed nested groups and Backup Operators)
    assert 'Get-LocalGroupMember -SID "S-1-5-32-544"' not in g
    # both accounts go through it
    assert "if ($StudioUser) { $studio = Get-StudioAccount $StudioUser }" in ps
    assert '$lanesAcct = Get-StudioAccount $LanesUser "-LanesUser"' in ps


# ------------------------------------------------------------------------- sshd

def test_sshd_allows_only_the_admin_and_the_lanes_account_and_no_password():
    ps = _ps().replace("\r\n", "\n")
    s = ps[ps.index('$sshdCfg = "C:\\ProgramData\\ssh\\sshd_config"'):ps.index("Restart-Service sshd")]
    # names: lower case, checked (right after the enrolment, before step 3), quoted
    early = ps[ps.index("# v0.181.351 (review): who may log in"):ps.index('Say "3/8')]
    assert "$sshLanes = $LanesUser.ToLowerInvariant()" in early
    assert "if ($sshAdmin -notmatch '^([a-z0-9][a-z0-9_.-]{0,14}\\\\)?[a-z0-9][a-z0-9 _.-]{0,19}$')" in early
    assert "if ($sshLanes -notmatch '^[a-z0-9][a-z0-9_.-]{0,19}$')" in early
    assert "$sshLanes = " not in s and "$sshAdmin = " not in s
    assert '"AllowUsers `"$sshAdmin`" `"$sshLanes`"`r`n"' in s
    assert '"PasswordAuthentication no`r`n"' in s and '"ChallengeResponseAuthentication no`r`n"' in s
    # review: KbdInteractiveAuthentication is unknown to OpenSSH before 8.7 (sshd -t refuses it)
    assert '"KbdInteractiveAuthentication no' not in ps
    # the managed block first in the file (before any Match: sshd keeps the first value), the
    # lanes account's Match block kept at the end
    new = s[s.index("$cfgNew = "):s.index("$cfgSshChanged = ($cfgNew -ne $cfgOld)")]
    assert new.index("# foundry-global begin") < new.index("AllowUsers") < \
        new.index("# foundry-global end") < new.index("$cfgBody.Trim()") < \
        new.index("# foundry-lanes begin") < new.index("Match User $sshLanes")
    assert new.lstrip().startswith('$cfgNew = "# foundry-global begin')
    # an earlier run's blocks are taken out first (one of each)
    assert '"(?s)# foundry-global begin.*?# foundry-global end[^\\n]*\\n?"' in s
    assert '"(?s)\\r?\\n?# foundry-lanes begin.*?# foundry-lanes end[^\\n]*\\n?"' in s
    # sshd -t (when this run changed the file), then sshd -T -C for each of the two accounts on
    # every run; put back only when this run changed it
    assert s.index("[IO.File]::WriteAllText($sshdCfg, $cfgNew, $Utf8)") < s.index("& $sshdExe -t") < \
        s.index('& $sshdExe -T -C "user=$sshWho,host=localhost,addr=127.0.0.1" 2>$null') < \
        s.index("if ($cfgOld) { [IO.File]::WriteAllText($sshdCfg, $cfgOld, $Utf8) }")
    chg = s[s.index("if ($cfgSshChanged) {"):s.index("if (-not $why) {")]
    assert "& $sshdExe -t" in chg and "-T -C" not in chg
    t = s[s.index("if (-not $why) {"):s.index("$global:LASTEXITCODE = 0", s.index("if (-not $why) {"))]
    assert "foreach ($sshWho in @($sshAdmin, $sshLanes)) {" in t
    assert '$_ -eq "passwordauthentication no"' in t
    assert "'^(kbdinteractiveauthentication|challengeresponseauthentication) '" in t
    assert "$kbd.Count -eq 0 -or @($kbd | Where-Object { $_ -notmatch ' no$' }).Count -gt 0" in t
    assert "@($sshAdmin, $sshLanes) -notcontains $_" in t
    # -T failing stops the run (no warning only any more)
    assert 'if ($dumpRc -ne 0) { $why = "sshd -T -C user=$sshWho did not run' in t
    assert "Warn \"sshd -T" not in s
    end = s[s.index("if ($why) {", s.index("$global:LASTEXITCODE = 0", s.index("if (-not $why) {"))):]
    assert end.index("if ($cfgSshChanged) {") < end.index("WriteAllText($sshdCfg, $cfgOld, $Utf8)") < \
        end.index("Put back as it was")
    assert re.search(r'Die "\$sshdCfg with Foundry\'s blocks[^"]*Put back as it was"', end)
    assert re.search(r'Die "\$sshdCfg \(as this run found it, with Foundry\'s blocks\): \$why\. Fix it', end)


# ------------------------------------------------------------------------- keys

def test_the_lanes_account_no_longer_reads_the_slot_key():
    ps = _ps()
    assert "& icacls $keyFile /grant" not in ps
    assert '"*$($lanesAcct.Sid):(R)"' not in ps
    # an earlier release's grant goes (and any other account's entry on it)
    assert 'Limit-FileAccess $keyFile @("S-1-5-32-544", "S-1-5-18", $lanesAcct.Me)' in ps
    f = _fn(ps, "Limit-FileAccess")
    assert "/inheritance:r /L" in f and '/remove "*$o" /L' in f
    assert "GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier])" in f


def test_the_lanes_key_is_asked_for_after_ready_and_written_like_the_slot_key():
    ps = _ps()
    ready = ps.index('Invoke-Helper @("ready")')
    lk = ps.index('Invoke-Helper @("lanes-key", $tmpLanesKey)')
    assert ready < lk < ps.index("& $py -m foundry_client doctor --platform")
    blk = ps[ready:lk]
    assert "$readyOk = ($rc -eq 0 -or $rc -eq 10)" in blk and "if ($readyOk) {" in blk
    assert ('Write-Private $lanesKeyFile ([IO.File]::ReadAllText($tmpLanesKey).Trim()) '
            '$lanesAcct.Sid "R"') in ps
    assert '$lanesKeyFile = Join-Path $slotDir "lanes-key.txt"' in ps
    # a lanes account changed: the old one loses the lanes key file too
    # v0.181.354 (D62): with the game mirrors
    assert "foreach ($x in @($lanes, $workDir, $stateDir, $rokitHome, $sec, $keyFile, $lanesKeyFile," in ps
    # the key is never printed
    for ln in ps.splitlines():
        if "Write-Host" in ln or ln.strip().startswith(("Ok ", "Warn ")):
            assert "ReadAllText($tmpLanesKey)" not in ln and "$lk" not in ln, ln


def test_write_private_never_leaves_a_key_readable_by_users():
    w = _fn(_ps(), "Write-Private")
    # a new folder of C:\Foundry only administrators and SYSTEM open, the file made there
    # (CreateNew), its own permissions set there, then moved into place
    assert '$stage = Join-Path $Root (".new-" + [guid]::NewGuid().ToString("N"))' in w
    assert "New-Item -ItemType Directory -Path $stage -ErrorAction Stop" in w
    assert w.index('& icacls $stage /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L') < \
        w.index("[IO.FileMode]::CreateNew") < w.index('& icacls $tmp /setowner "*S-1-5-32-544" /L') < \
        w.index("& icacls $tmp /inheritance:r /grant:r @grants /L") < w.index("[IO.File]::Move($tmp, $Path)")
    assert '$grants = @("*S-1-5-32-544:(F)", "*S-1-5-18:(F)")' in w
    assert "WriteAllText" not in w
    assert "Remove-Item -LiteralPath $stage -Recurse -Force" in w
    # a link at the destination is refused right before the move, and the folder too
    # (code review: the lanes account may empty secrets\lane and make it a junction)
    assert w.rindex("ReparsePoint") < w.index("[IO.File]::Move(")
    last = w[w.index("& icacls $tmp /inheritance:r"):w.index("[IO.File]::Move(")]
    assert "foreach ($x in $dir, $Path)" in last and "ReparsePoint" in last


def test_every_add_type_in_the_windows_scripts_turns_its_warnings_off():
    """Code review: Windows PowerShell 5.1 makes a compiler warning an Add-Type error."""
    root = Path(__file__).resolve().parents[1]
    files = [root / "install" / "slot.ps1"] + sorted(
        (root / "contrib" / "studio-slot" / "windows").glob("*.ps1"))
    n = 0
    for f in files:
        s = f.read_text(encoding="utf-8")
        for m in re.finditer(r"Add-Type -TypeDefinition @['\"]\r?\n", s):
            n += 1
            assert s[m.end():].startswith("#pragma warning disable 169, 414, 649"), (f.name, m.start())
    assert n >= 4


def _helper(tmp_path) -> Path:
    ps = _ps()
    m = re.search(r"\$Helper = @'\n(.*?)\n'@\n", ps, re.S)
    f = tmp_path / "api.py"
    f.write_text(m.group(1), encoding="utf-8")
    return f


class _Router:
    """A stand-in router on 127.0.0.1: answers each path with (status, body) and keeps what it got."""

    def __init__(self, answers):
        self.answers, self.got = answers, []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.got.append((self.path, self.headers.get("Authorization"), self.rfile.read(n)))
                st, body = outer.answers[self.path]
                raw = json.dumps(body).encode()
                self.send_response(st)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _run_helper(tmp_path, router, *args, extra=None):
    key = tmp_path / "slot-key.txt"
    key.write_text("fnd_slotkey_" + "s" * 30, encoding="utf-8")
    env = {**os.environ, "ROUTER": router.url, "FINGERPRINT": "", "OUT": str(tmp_path / "enroll.json"),
           "KEYFILE": str(key), **(extra or {})}
    return subprocess.run([sys.executable, "-I", str(_helper(tmp_path)), *args], env=env,
                          capture_output=True, text=True, timeout=60, cwd=str(tmp_path))


def test_the_helper_writes_a_lanes_key_only_when_it_looks_like_one(tmp_path):
    good = "fnd_" + "L" * 43
    r = _Router({"/v1/foundry/secrets/lanes-key": (200, {"key": good, "name": "slot-w lanes key",
                                                         "lanes_user": "slotlanes", "rotated": True})})
    try:
        out = tmp_path / "lk.txt"
        p = _run_helper(tmp_path, r, "lanes-key", str(out))
        assert p.returncode == 0, p.stderr
        assert out.read_text(encoding="utf-8") == good
        assert good not in p.stdout + p.stderr                # never printed
        path, auth, body = r.got[-1]
        assert path == "/v1/foundry/secrets/lanes-key" and auth == "Bearer fnd_slotkey_" + "s" * 30
        assert json.loads(body) == {}
        # a key that is not a client key: nothing written
        r.answers["/v1/foundry/secrets/lanes-key"] = (200, {"key": "two words\nand a line"})
        bad = tmp_path / "bad.txt"
        p = _run_helper(tmp_path, r, "lanes-key", str(bad))
        assert p.returncode != 0 and not bad.exists() and "not a client key" in p.stderr
        # before a ready with -LanesUser the router answers 409: nothing written, its reason shown
        r.answers["/v1/foundry/secrets/lanes-key"] = (
            409, {"error": {"message": "this slot has no lanes account yet", "code": "no_lanes_user"}})
        none = tmp_path / "none.txt"
        p = _run_helper(tmp_path, r, "lanes-key", str(none))
        assert p.returncode != 0 and not none.exists() and "no lanes account yet" in p.stderr
        # an existing file is never written through
        out.write_text("old", encoding="utf-8")
        r.answers["/v1/foundry/secrets/lanes-key"] = (200, {"key": good})
        p = _run_helper(tmp_path, r, "lanes-key", str(out))
        assert p.returncode != 0 and out.read_text(encoding="utf-8") == "old"
    finally:
        r.close()


def test_the_helper_stops_on_a_locked_lanes_account_and_names_a_slot_kept_off(tmp_path):
    r = _Router({"/v1/foundry/secrets/ready": (
        409, {"error": {"message": "the lanes account is changed on Access → Machines by an admin",
                        "code": "lanes_user_locked"}})})
    try:
        p = _run_helper(tmp_path, r, "ready", extra={"LANES_USER": "other", "STUDIO_GATE": "0"})
        assert p.returncode == 9 and "changed on Access" in p.stderr
        assert json.loads(r.got[-1][2]) == {"studio_gate": False, "lanes_user": "other"}
        r.answers["/v1/foundry/secrets/ready"] = (200, {"ok": True, "enabled": False,
                                                        "switched_off_by": "victor",
                                                        "note": "the slot stays switched off"})
        p = _run_helper(tmp_path, r, "ready", extra={"LANES_USER": "slotlanes"})
        assert p.returncode == 10
        assert "the slot stays switched off" in p.stdout and "switched off by victor" in p.stdout
        r.answers["/v1/foundry/secrets/ready"] = (200, {"ok": True, "enabled": True})
        p = _run_helper(tmp_path, r, "ready", extra={"LANES_USER": "slotlanes"})
        assert p.returncode == 0
    finally:
        r.close()
    ps = _ps()
    assert 'if ($rc -eq 9) { Die "the router keeps this slot\'s lanes account' in ps


# ------------------------------------------------------------------------- folders

def test_accounts_write_below_their_folders_never_the_folders_themselves():
    ps = _ps()
    g = _fn(ps, "Grant-AccountFolder")
    assert g.index("Assert-NoReparse $Path $Who") < g.index("& icacls")
    assert '& icacls $Path /grant:r "*${Sid}:(RD,X,RA,REA,RC,S,WD,AD)" /L | Out-Null' in g
    assert '& icacls $Path /grant "*${Sid}:(OI)(CI)(IO)M" /L | Out-Null' in g
    on_folder = re.search(r'\(RD,X,RA,REA,RC,S,WD,AD\)', g).group(0)
    for r in ("DE", "WDAC", "WO", "WA", "WEA", "DC", "F", "M"):
        assert r not in on_folder.strip("()").split(","), r
    # lanes, work and state: the link check right before, /L, the lanes account below only
    loop = ps[ps.index("foreach ($d in $lanes, $workDir, $stateDir, $rokitHome) {"):]
    loop = loop[:loop.index("Limit-FileAccess $keyFile")]
    # v0.181.354 (D62, A-M1): Close-AccountFolder walks the folder first, takes inheritance off
    # and removes every other account's entry (this account's too) before the grant
    assert loop.index("Close-AccountFolder $d @($lanesAcct.Sid)") < loop.index("Grant-AccountFolder $d $lanesAcct.Sid")
    close = _fn(ps, "Close-AccountFolder")
    assert close.index("Assert-NoReparse $Path $Who") < close.index("& icacls") and "/L" in close
    assert "(OI)(CI)M" not in loop
    # the relay folder: the link check (Studio account), /L, the Studio account below only
    rel = ps[ps.index('$relayDir = Join-Path $slotDir "relay"'):ps.index("$place = Read-SlotPlace")]
    assert rel.index('Assert-NoReparse $relayDir "the Studio account"') < rel.index("& icacls $relayDir") < \
        rel.index('Grant-AccountFolder $relayDir $studio.Sid "the Studio account"')
    cmd = rel[rel.index("& icacls $relayDir"):rel.index("| Out-Null", rel.index("& icacls $relayDir"))]
    assert cmd.rstrip().endswith("/L") and "$studio.Sid" not in cmd
    assert '"*$($studio.Sid):(OI)(CI)M"' not in ps
    # secrets: /L on its grants, the link check again right before them
    lock = _fn(ps, "Lock-LanesFolder")
    # (the link check right before the grants: the second of the three walks; the third runs
    # right before the reset)
    walks = [m.start() for m in re.finditer(re.escape("Assert-NoReparse $Path"), lock)]
    assert len(walks) == 3
    assert lock.index("/setowner") < walks[1] < lock.index("/inheritance:r") < walks[2] < lock.index("/reset /T")
    assert '"*${Sid}:(CI)(RD,X,RA,REA,RC,S,WD)" /L' in lock and '"*${Sid}:(OI)(IO)M" /L' in lock


def test_every_icacls_on_a_path_another_account_writes_passes_l():
    ps = _ps()
    lines = ps.splitlines()
    # admin-only paths: the root (other accounts read), the two ssh key files in ProgramData
    admin_only = ("& icacls $Root ", "& icacls $ak ", "& icacls $lanesAk ")
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s.startswith("& icacls") or s.startswith(admin_only):
            continue
        cmd = s
        j = i
        while cmd.endswith("`"):
            j += 1
            cmd = cmd[:-1] + " " + lines[j].strip()
        assert re.search(r"\s/L\b", cmd), f"slot.ps1:{i + 1}: {s}"


def test_the_admins_pulls_go_to_an_admin_only_folder():
    ps = _ps()
    f = _fn(ps, "Lock-AdminFolder")
    assert '& icacls $Path /setowner "*S-1-5-32-544" /T /L /C /Q' in f
    assert '& icacls $Path /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L' in f
    assert "ReparsePoint" in f
    sec = ps[ps.index('Say "6/8 secrets"'):ps.index('Say "7/8')]
    assert '$adminSec = Join-Path $slotDir "admin-secrets"' in sec and "Lock-AdminFolder $adminSec" in sec
    assert "$env:FOUNDRY_SECRETS_DIR = $adminSec" in sec
    assert sec.index("Lock-AdminFolder $adminSec") < sec.index('contrib\\studio-slot\\slot-secrets.py')
    assert "$env:FOUNDRY_SECRETS_DIR = $sec" not in ps
    # the lanes client's keys are read from the admin's own pull
    cl = ps[ps.index('Say "7/8'):]
    assert "$f = Join-Path $adminSec $p[1]" in cl
    # C:\Foundry\secrets stays the lanes account's
    assert "Lock-LanesFolder $sec $lanesAcct.Sid" in sec


# ------------------------------------------------------------------------- router values

def test_router_values_are_checked_before_any_url_or_path():
    ps = _ps()
    # the release from /health before the GitHub URL
    # (v0.181.358: ASCII digits only, 1-9 each, nothing after: \z, not $)
    chk = ps.index("if ($rv -and $rv -cnotmatch '^[0-9]{1,9}\\.[0-9]{1,9}\\.[0-9]{1,9}\\z') { Die ")
    assert chk < ps.index('"https://raw.githubusercontent.com/Vipast82/foundry-router/v$rv/install/slot.ps1"')
    # right after the enrolment: the release, the project, the game, the fingerprint
    ver = ps.index("if ($version -notmatch '^\\d+\\.\\d+\\.\\d+$') { Die ")
    proj = ps.index("if ($project -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$' -or $game -notmatch "
                    "'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$') {")
    assert ps.index('$version = [string](Invoke-Helper @("get", "router_version"))') < ver < proj
    for use in ("WriteAllText($slotJson", '--branch "v$version"', '$mirror = Join-Path $slotDir "$game.git"',
                '$store = Join-Path $lanes "$project.git"', 'Say "4/8 Foundry v$version"'):
        assert proj < ps.index(use), use
    assert "$pinned -notmatch '^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){31}$'" in ps
    # a forged value is shown cut and printable only
    assert "function Format-Shown([string]$t)" in ps and "'[^\\x20-\\x7e]'" in ps


# ------------------------------------------------------------------------- pins

def test_pip_and_npm_install_exact_versions():
    ps = _ps()
    assert re.search(r'^\$PipVersion = "\d+\.\d+\.\d+"$', ps, re.M)
    pins = dict(re.findall(r'"([a-z-]+)" = "([^"]+)"', ps[ps.index("$PipPins = [ordered]@{"):
                                                       ps.index("}", ps.index("$PipPins = [ordered]@{"))]))
    assert set(pins) == {"mcp", "keyring", "pystray", "pillow", "tomli-w", "msgpack", "psutil"}
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in pins.values()), pins
    # the slot image pins the same tomli-w, psutil and msgpack
    df = (ROOT / "contrib" / "studio-slot" / "Dockerfile").read_text(encoding="utf-8")
    for k in ("tomli-w", "psutil", "msgpack"):
        assert f'"{k}=={pins[k]}"' in df, k
    # the client's extras are all held
    import tomllib
    pp = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for dep in pp["project"]["optional-dependencies"]["client"]:
        assert re.split(r"[<>=!\[ ]", dep)[0].lower() in pins, dep
    step = ps[ps.index('Say "4/8 Foundry'):ps.index('Say "5/8')]
    assert '& $py -m pip install -q --disable-pip-version-check "pip==$PipVersion"' in step
    assert '& $py -m pip install -q --disable-pip-version-check -c $cons -e "$app[client]"' in step
    assert "--upgrade pip" not in step
    assert '$req = Join-Path $app "requirements.txt"' in step
    rx = re.search(r"if \(\$ln -match '([^']+)'\)", step).group(1)
    got = {}
    for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        m = re.match(rx, ln)
        if m:
            got[m.group(1).lower()] = m.group(3)
    assert got.get("fastapi") and got.get("uvicorn") and "mcp" not in got   # mcp's line is a range
    # npm: exact versions, --ignore-scripts for Kilo only (OpenCode's postinstall copies its binary)
    assert '@("@kilocode/cli", $Pins.KILO_VERSION, $Pins.KILO_INTEGRITY, $true)' in step
    assert '@("@opencode/cli", $Pins.OPENCODE_VERSION, $Pins.OPENCODE_INTEGRITY, $false)' in step
    assert 'if ($p[3]) { $npmArgs += "--ignore-scripts" }' in step
    assert "if ([string]$p[1] -notmatch '^\\d+\\.\\d+\\.\\d+$') { Die " in step
    assert step.index("dist.integrity") < step.index("& npm @npmArgs")


# ------------------------------------------------------------------------- slot-keys-win.py

def _keys_mod():
    spec = importlib.util.spec_from_file_location("slot_keys_win_v351", ROOT / "install" / "slot-keys-win.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_key_sync_writes_the_lanes_keys_only_at_their_place():
    mod = _keys_mod()
    assert mod.lanes_keys_path({}) == ""
    assert mod.lanes_keys_path({"lanes_keys": "C:\\ProgramData\\ssh\\foundry_lanes_keys"}) == mod.LANES_AK
    assert mod.lanes_keys_path({"lanes_keys": "c:/programdata/ssh/FOUNDRY_LANES_KEYS"}) == mod.LANES_AK
    for bad in ("C:/Users/slotlanes/.ssh/authorized_keys", "C:/Foundry/lanes/keys",
                "C:/ProgramData/ssh/administrators_authorized_keys"):
        assert mod.lanes_keys_path({"lanes_keys": bad}) == "", bad


def test_the_key_sync_logs_pending_host_keys_and_carries_on(tmp_path, monkeypatch, capsys):
    mod = _keys_mod()
    base = tmp_path / "studio-slot"
    base.mkdir()
    r = _Router({"/v1/foundry/secrets/host-keys": (200, {"ok": True, "pending": True,
                                                         "note": "these host keys differ from the accepted ones"})})

    def get(self):                           # the workstation keys to allow
        raw = json.dumps({"keys": ["ssh-ed25519 " + "A" * 68 + " ws"]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    r.srv.RequestHandlerClass.do_GET = get
    try:
        (base / "slot.json").write_text(json.dumps({"router": r.url, "fingerprint": ""}), encoding="utf-8")
        (base / "slot-key.txt").write_text("fnd_slotkey", encoding="utf-8")
        monkeypatch.setattr(mod, "host_keys", lambda *a: ["ssh-ed25519 " + "H" * 68])
        ak = tmp_path / "ak"
        assert mod.main(["--root", str(tmp_path), "--authorized-keys", str(ak)]) == 0
        err = capsys.readouterr().err
        assert "host keys changed: these host keys differ from the accepted ones" in err
        assert "ssh-ed25519 " + "A" * 68 + " ws foundry-managed" in ak.read_text(encoding="utf-8")
    finally:
        r.close()


# ------------------------------------------------------------------------- review fixes

def _run_ps(shell: str, tmp_path: Path, text: str, env: dict | None = None, name: str = "t.ps1"):
    """A PowerShell script made of installer functions and stand-ins (never the installer, never
    an ACL or account change), run from tmp_path."""
    f = tmp_path / name
    f.write_text(text, encoding="utf-8")
    return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                           str(f)], capture_output=True, text=True, timeout=180, cwd=str(tmp_path),
                          env={**os.environ, **(env or {})})


_DIE = 'function Die([string]$t) { [Console]::Out.WriteLine("DIE: $t"); exit 1 }\n'


def _who_block(ps: str) -> str:
    a = ps.index("    # v0.181.351 (review): who may log in")
    return ps[a:ps.index("    # v0.181.347 (D60): the lanes account's keys (slot-keys-win.py", a)]


def test_who_logs_in_is_checked_right_after_the_enrolment():
    ps = _ps()
    blk = _who_block(ps)
    # after the router's values are checked, before slot.json, the spec check and step 3
    assert ps.index("if ($pinned -and $pinned -notmatch") < ps.index(blk) < \
        ps.index("[IO.File]::WriteAllText($slotJson") < ps.index('Say "2/8 this PC against') < \
        ps.index('Say "3/8')
    assert 'Invoke-Helper @("get", "ssh_user")' in blk
    assert 'Invoke-Helper @("get", "settings.lanes_user")' in blk
    assert "older than v0.181.351" in blk
    assert "Run the installer as $routerAdmin, or have an admin change the slot's admin account on Access -> Machines" in blk
    assert "an admin changes it on Access -> Machines (the slot's Settings) first" in blk


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("me,ssh_user,stored,lanes,want", [
    ("PC1\\Admin", "admin", "", "SlotLanes", "PASSED admin slotlanes"),
    ("PC1\\Admin", "ADMIN", "slotlanes", "SlotLanes", "PASSED admin slotlanes"),      # any case
    ("PC1\\Admin", "", "", "slotlanes", "DIE: the router's answer names no admin account"),
    ("PC1\\Admin", "victor", "", "slotlanes",
     "DIE: the coordinator logs in to this slot as 'victor' (the slot's ssh user on Access -> Machines), "
     "but this installer runs as 'PC1\\Admin'"),
    ("CORP\\admin", "admin", "", "slotlanes", "DIE: the coordinator logs in to this slot as 'admin'"),
    ("PC1\\Admin", "a;b", "", "slotlanes", "DIE: the router's admin account for this slot is not an account name"),
    ("PC1\\Admin", "admin", "otherlanes", "slotlanes",
     "DIE: the router keeps 'otherlanes' as this slot's lanes account, not 'slotlanes'"),
])
def test_the_installer_stops_unless_it_runs_as_the_router_s_admin_with_its_lanes_account(
        tmp_path, shell, me, ssh_user, stored, lanes, want):
    ps = _ps()
    text = (_DIE + _fn(ps, "Format-Shown") + "\n" +
            '$Root = "C:\\Foundry"\n'
            '$env:COMPUTERNAME = "PC1"\n'
            "$lanesAcct = @{ MeName = $env:FAKE_ME }\n"
            "$LanesUser = $env:FAKE_LANES\n"
            '$answers = @{ "ssh_user" = $env:FAKE_SSH_USER; "settings.lanes_user" = $env:FAKE_STORED }\n'
            "function Invoke-Helper([string[]]$HelperArgs) { $answers[$HelperArgs[1]] }\n" +
            _who_block(ps) +
            '[Console]::Out.WriteLine("PASSED $sshAdmin $sshLanes")\n')
    r = _run_ps(shell, tmp_path, text, {"FAKE_ME": me, "FAKE_SSH_USER": ssh_user, "FAKE_STORED": stored,
                                        "FAKE_LANES": lanes})
    out = r.stdout.strip().splitlines()
    assert out and out[-1].startswith(want), r.stdout + r.stderr
    if want.startswith("DIE"):
        assert r.returncode == 1 and "Nothing else changed" in out[-1]


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("changed", [False, True])
def test_a_stop_after_a_code_says_the_lanes_account_pulls_nothing(tmp_path, shell, changed):
    """Check of the fixes: with a code the enrolment already made a new slot key and the router
    dropped the lanes key; the stop says so."""
    ps = _ps()
    text = (_DIE + _fn(ps, "Format-Shown") + "\n" +
            '$Root = "C:\\Foundry"\n$env:COMPUTERNAME = "PC1"\n'
            "$lanesAcct = @{ MeName = 'PC1\\Admin' }\n$LanesUser = 'slotlanes'\n"
            f"$keysChanged = ${str(changed).lower()}\n"
            '$answers = @{ "ssh_user" = "victor"; "settings.lanes_user" = "" }\n'
            "function Invoke-Helper([string[]]$HelperArgs) { $answers[$HelperArgs[1]] }\n" +
            _who_block(ps))
    r = _run_ps(shell, tmp_path, text)
    out = r.stdout.strip().splitlines()
    assert out and out[-1].startswith("DIE: the coordinator logs in"), r.stdout + r.stderr
    assert ("the lanes account's key no longer works" in out[-1]) is changed


def test_the_helper_reads_ssh_user_and_the_stored_lanes_account(tmp_path):
    f = _helper(tmp_path)
    ans = tmp_path / "enroll.json"

    def get(key):
        return subprocess.run([sys.executable, "-I", str(f), "get", key], capture_output=True, text=True,
                              timeout=60, env={**os.environ, "OUT": str(ans)}).stdout.strip()
    ans.write_text(json.dumps({"ssh_user": "Admin", "settings": {"lanes_user": "slotlanes"}}), encoding="utf-8")
    assert get("ssh_user") == "Admin" and get("settings.lanes_user") == "slotlanes"
    ans.write_text(json.dumps({"settings": {}}), encoding="utf-8")         # an older router
    assert get("ssh_user") == "" and get("settings.lanes_user") == ""


@pytest.mark.skipif(not SHELLS or not Path(PS51).exists(), reason="no Windows PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_installer_takes_exactly_one_line_from_the_account_check(tmp_path, shell):
    """Test-StandardAccount runs a stand-in for account-check.ps1 (its $AccountCheckPs1), with
    Windows PowerShell by its full path, as it runs the real one; Lock-Folder is a stand-in (no
    ACL change here)."""
    ps = _ps()
    stand_in = ('param([string]$User = "")\n'
                "foreach ($l in $env:FAKE_LINES.Split('|')) { [Console]::Out.WriteLine($l) }\n"
                "exit [int]$env:FAKE_RC\n")
    text = ("function Lock-Folder([string]$Path) { New-Item -ItemType Directory -Force -Path $Path | Out-Null }\n"
            "$Utf8 = New-Object System.Text.UTF8Encoding($false)\n"
            "$AccountCheckPs1 = @'\n" + stand_in + "'@\n" +
            _fn(ps, "Test-StandardAccount") + "\n"
            '[Console]::Out.WriteLine("VERDICT " + (Test-StandardAccount "slotlanes"))\n')
    for lines, rc, want in (("standard", 0, "standard"),
                            ("admin: right SeDebugPrivilege", 3, "admin: right SeDebugPrivilege"),
                            ("unknown: disabled", 4, "unknown: disabled"),
                            ("standard|standard", 0, "unknown: account-check.ps1 answered 2 lines, not one"),
                            ("WARNING: something|standard", 0, "unknown: account-check.ps1 answered 2 lines, not one"),
                            ("standard", 3, "unknown: account-check.ps1 answered 'standard' (exit 3)")):
        r = _run_ps(shell, tmp_path, text, {"FAKE_LINES": lines, "FAKE_RC": str(rc)})
        got = [x for x in r.stdout.splitlines() if x.startswith("VERDICT ")]
        assert got == ["VERDICT " + want], (lines, r.stdout + r.stderr)


def _link_fns(ps: str) -> str:
    return (_DIE + 'function Test-Exit([string]$What, [switch]$Soft) { }\n' +
            _fn(ps, "Get-LinkCount") + "\n" + _fn(ps, "Assert-OneName") + "\n" + _fn(ps, "Assert-NoReparse") + "\n")


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_a_file_with_another_name_stops_the_walk_before_any_icacls(tmp_path, shell):
    """Assert-NoReparse (run before every recursive icacls on a folder another account writes)
    and Assert-OneName on a real hard link in tmp_path."""
    ps = _ps()
    d = tmp_path / "lanes"
    (d / "store" / "objects").mkdir(parents=True)
    one = d / "store" / "objects" / "a.txt"
    one.write_text("x", encoding="utf-8")
    walk = _link_fns(ps) + ('Assert-NoReparse $env:FAKE_DIR\n'
                            'Assert-OneName $env:FAKE_FILE\n'
                            '[Console]::Out.WriteLine("WALKED")\n')
    env = {"FAKE_DIR": str(d), "FAKE_FILE": str(one)}
    r = _run_ps(shell, tmp_path, walk, env)
    assert r.stdout.strip().splitlines()[-1] == "WALKED", r.stdout + r.stderr
    other = tmp_path / "elsewhere.txt"                 # "a file of the system", linked in
    os.link(one, other)
    r = _run_ps(shell, tmp_path, walk, env)
    last = r.stdout.strip().splitlines()[-1]
    assert r.returncode == 1 and last.startswith(f"DIE: {one} has 2 names (hard links) in a folder the "
                                                 "lanes account may change"), r.stdout + r.stderr
    assert "Remove that name, then run this again" in last
    r = _run_ps(shell, tmp_path, _link_fns(ps) + 'Assert-OneName $env:FAKE_FILE\n', env)
    assert r.returncode == 1 and "has 2 names (hard links)" in r.stdout
    other.unlink()
    r = _run_ps(shell, tmp_path, walk, env)
    assert r.stdout.strip().splitlines()[-1] == "WALKED", r.stdout + r.stderr
    # a count that cannot be read is no count of 1
    t = _link_fns(ps) + '[Console]::Out.WriteLine("N " + (Get-LinkCount (Join-Path $env:FAKE_DIR "none.txt")))\n'
    assert "N -1" in _run_ps(shell, tmp_path, t, env).stdout


def test_every_recursive_icacls_on_another_account_s_folder_walks_it_first():
    ps = _ps()
    nr = _fn(ps, "Assert-NoReparse")
    # files: their names counted (never a link followed), a count other than 1 stops the run
    assert "if ($e -is [IO.DirectoryInfo]) { $todo.Push($e); continue }" in nr
    assert nr.index("$n = Get-LinkCount $e.FullName") < nr.index("if ($n -ne 1) {")
    lc = _fn(ps, "Get-LinkCount")
    assert "0x00200000 | 0x02000000" in lc and "GetFileInformationByHandle" in lc and "return -1" in lc
    # the same reader as studio-reset.ps1's
    rs = (WIN / "studio-reset.ps1").read_text(encoding="utf-8")
    for s in ("CreateFileW(path, 0x80, 7, IntPtr.Zero, 3,", "0x00200000 | 0x02000000, IntPtr.Zero)) {",
              "return i.Links;"):
        assert s in lc and s in rs, s
    # Lock-LanesFolder: the walk before its /setowner /T, and again right before its /reset /T
    lock = _fn(ps, "Lock-LanesFolder")
    assert lock.index("Assert-NoReparse $Path") < lock.index("/setowner")
    assert lock.rindex("Assert-NoReparse $Path") > lock.index("(OI)(IO)M") and \
        lock.rindex("Assert-NoReparse $Path") < lock.index("/reset /T")
    # both C:\Foundry-wide /setowner /T: lanes, secrets, work, state and the relay folder first
    for root in [m.start() for m in re.finditer(re.escape('& icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q'), ps)]:
        before = ps[ps.rindex("{ Assert-NoReparse $d }", 0, root):root]
        assert 'Assert-NoReparse (Join-Path $slotDir "relay") "the Studio account"' in before
    assert ps.count('Assert-NoReparse (Join-Path $slotDir "relay") "the Studio account"') == 2
    # the clean-up of an earlier lanes account: a walk (folders) or one name (files) first
    i = ps.index("if ($oldLanesSid) {\n        $mirrorsNow")
    blk = ps[i:ps.index("if ($prevLanes) {", i)]
    assert blk.index('Assert-NoReparse $x "another account" } else { Assert-OneName $x }') < \
        blk.index('& icacls $x /remove:g "*$oldLanesSid" /T /L')
    # the slot key's entries: one name, no link
    assert _fn(ps, "Limit-FileAccess").index("Assert-OneName $Path") < _fn(ps, "Limit-FileAccess").index("& icacls")
    # every recursive icacls is one of these (Lock-AdminFolder's folder is administrators' only)
    rec = [ln.strip() for ln in ps.splitlines() if ln.strip().startswith("& icacls") and
           re.search(r"\s/T\b", ln)]
    assert sorted(rec) == sorted([
        '& icacls $Path /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null',          # Lock-AdminFolder
        '& icacls (Join-Path $Path "*") /reset /T /L /C /Q | Out-Null',             # Lock-AdminFolder
        '& icacls $Path /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null',          # Lock-LanesFolder
        '& icacls (Join-Path $Path "*") /reset /T /L /C /Q | Out-Null',             # Lock-LanesFolder
        '& icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null',          # early
        '& icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q | Out-Null',          # step 5
        # v0.181.354 (D62): a failure there stops the run (no exit code thrown away)
        '& icacls $x /remove:g "*$oldLanesSid" /T /L /C /Q | Out-Null',
        '& icacls $oldRelay /remove:g "*$oldStudioSid" /T /L /C /Q | Out-Null']), rec


def test_the_folders_another_account_writes_below_are_never_empty():
    ps = _ps()
    k = _fn(ps, "Set-KeepFile")
    # administrators' file, nothing inherited, Users read: the account cannot remove it (its
    # Modify comes by inheritance, and the folder gives it no delete-child)
    assert ('Write-Private $f "Foundry keeps this folder from being empty (install\\slot.ps1, '
            'v0.181.351). Do not remove it.`n" "S-1-5-32-545" "R"') in k
    assert '$f = Join-Path $Dir ".foundry-keep"' in k
    # one already right is kept (a rewrite removes it first: the folder empty for a moment)
    assert k.index('.GetOwner([Security.Principal.SecurityIdentifier]).Value -eq "S-1-5-32-544"') < \
        k.index("if ($keep) { return }") < k.index("Write-Private $f")
    for s in ("$acl.AreAccessRulesProtected", "((Get-LinkCount $f) -eq 1)", "ReparsePoint"):
        assert s in k, s
    # lanes, work and state: before the lanes account's grant; the relay folder: before the
    # Studio account's
    loop = ps[ps.index("foreach ($d in $lanes, $workDir, $stateDir, $rokitHome) {"):]
    loop = loop[:loop.index("Limit-FileAccess $keyFile")]
    # v0.181.354 (D62): Close-AccountFolder holds the link walk
    assert loop.index("Close-AccountFolder $d @($lanesAcct.Sid)") < loop.index("Set-KeepFile $d") < \
        loop.index("Grant-AccountFolder $d $lanesAcct.Sid")
    rel = ps[ps.index('$relayDir = Join-Path $slotDir "relay"'):ps.index("$place = Read-SlotPlace")]
    assert rel.index("& icacls $relayDir") < rel.index("Set-KeepFile $relayDir") < \
        rel.index('Grant-AccountFolder $relayDir $studio.Sid "the Studio account"')
    # the folder itself: still no delete-child (DC) for the account
    g = _fn(ps, "Grant-AccountFolder")
    assert "DC" not in re.search(r"\(RD,X,RA,REA,RC,S,WD,AD\)", g).group(0)


def test_a_slot_key_an_earlier_release_let_the_lanes_account_read_is_named_at_the_end():
    ps = _ps()
    f = _fn(ps, "Limit-FileAccess")
    # every Allow entry for another account, inherited or its own, read before they go
    assert f.index("GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])") < \
        f.index("& icacls $Path /inheritance:r /L")
    assert "return $before" in f and "if (-not (Test-Path -LiteralPath $Path)) { return @() }" in f
    assert '$slotKeyReaders = @(Limit-FileAccess $keyFile @("S-1-5-32-544", "S-1-5-18", $lanesAcct.Me))' in ps
    assert ps.index("$slotKeyReaders = @()") < ps.index("\ntry {")
    end = ps[ps.index('Write-Host "`nLeft for you:'):]
    assert "if ($slotKeyReaders.Count -gt 0) {" in end
    assert ("make a new code on Access -> Machines and run this again: the old slot key was "
            "readable by $by") in end
    assert '$by = if ($byLanes) { "the lanes account" } else {' in end
    assert "($slotKeyReaders -contains $lanesAcct.Sid) -or ($oldLanesSid -and ($slotKeyReaders -contains $oldLanesSid))" in end


def test_the_account_check_reads_two_more_groups_and_the_rights():
    t = _ac()
    for sid in ("S-1-5-32-578", "S-1-5-32-582"):
        assert f'"{sid}"' in t, sid
    assert "Hyper-V Administrators -578" in t and "Storage Replica" in t
    for r in ("SeImpersonatePrivilege", "SeBackupPrivilege", "SeRestorePrivilege", "SeDebugPrivilege",
              "SeTakeOwnershipPrivilege", "SeLoadDriverPrivilege", "SeManageVolumePrivilege",
              "SeTcbPrivilege", "SeCreateTokenPrivilege", "SeAssignPrimaryTokenPrivilege",
              "SeRelabelPrivilege"):
        assert f'"{r}"' in t[t.index("$DangerRights = @("):t.index("$CarriedSids = @(")], r
    # the groups a signed-in account carries; never SERVICE (only a service carries it)
    carried = t[t.index("$CarriedSids = @("):t.index("function Initialize-Lsa")]
    for sid in ("S-1-1-0", "S-1-5-11", "S-1-5-4", "S-1-5-3", "S-1-5-2", "S-1-5-113"):
        assert f'"{sid}"' in carried, sid
    assert '"S-1-5-6"' not in carried
    # through the LSA (C#), one policy handle per read, freed
    for s in ("LsaOpenPolicy", "LsaEnumerateAccountRights", "LsaFreeMemory", "LsaClose", "0x00000800",
              "st == 0xC0000034", "#pragma warning disable 169, 414, 649"):
        assert s in t, s
    v = _fn(t, "Get-RightsVerdict")
    assert 'return "admin: right $r"' in v and 'return "admin: right $r through $who"' in v
    assert 'return "unknown: the rights of $who could not be read ($why)"' in v
    assert 'return "unknown: the members of $($g.Name) could not be read"' in v
    # a right held wins over a doubt from the groups; a doubt over a rights read that failed
    inv = t[t.index("$rv = Get-RightsVerdict $sid"):]
    assert inv.index('if ($rv -like "admin: *") { Out-Verdict $rv 3 }') < \
        inv.index('if ($doubt) { Out-Verdict "unknown: $doubt" 4 }') < inv.index("if ($rv) { Out-Verdict $rv 4 }") < \
        inv.index('Out-Verdict "standard" 0')
    # nothing here may end the installer's here-string that carries this file
    assert "\n'@" not in t


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_rights_reader_compiles_in_both_powershells_with_no_warning(tmp_path, shell):
    """Only Add-Type of the account check's C# (nothing is read from this PC's LSA): Windows
    PowerShell treats a compiler warning as an error."""
    t = _ac()
    src = re.search(r'Add-Type -TypeDefinition @"\n(.*?)\n"@', t, re.S).group(1)
    assert "$" not in src and "`" not in src             # a double-quoted here-string: nothing expands
    (tmp_path / "src.cs").write_text(src, encoding="utf-8")
    r = _run_ps(shell, tmp_path, "$ErrorActionPreference = 'Stop'\n"
                "Add-Type -TypeDefinition ([IO.File]::ReadAllText((Join-Path $PSScriptRoot 'src.cs')))\n"
                "[Console]::Out.WriteLine('TYPE ' + [bool]('FoundryAccountRights' -as [type]))\n")
    assert r.stdout.strip().splitlines()[-1] == "TYPE True", r.stdout + r.stderr


# ------------------------------------------------------------------------- docs

def test_the_docs_describe_the_new_state_and_keep_the_hold():
    for rel in ("docs/INSTALL_SLOTS.md", "docs/WINDOWS_SLOT_RUNBOOK.md"):
        t = (ROOT / rel).read_text(encoding="utf-8")
        assert "**Do not enrol a Windows slot yet" in t[:600], rel
    rb = (ROOT / "docs" / "WINDOWS_SLOT_RUNBOOK.md").read_text(encoding="utf-8")
    flat = " ".join(rb.split())
    assert "The Studio account can no longer ssh" in flat
    assert "there is no password ssh at all" in flat
    assert "`ssh <studio account>@<slot>` is refused" in flat
    assert "lanes-account: <lanes account> standard" in flat
    assert "change it on Access -> Machines" in flat or "changes it on Access -> Machines first" in flat
    assert "ssh-keygen -lf" in flat
    # review: the admin account, OpenSSH's version, Entra / domain / orphaned SIDs, the old slot
    # key, the keep files, hard links, sshd -T per account
    for s in ("The installer stops before it touches sshd when it runs as another account",
              'sshd.exe" -V`', "`ChallengeResponseAuthentication no`", "Microsoft Entra ID",
              "orphaned SID", "reads as `unknown`", "the coordinator gives the slot no lane work",
              "make a new code on Access -> Machines and run this again: the old slot key was "
              "readable by the lanes account", "`.foundry-keep`", "more than one name (a hard link)",
              "`sshd -T -C user=<account>,...`", "Hyper-V Administrators", "Local Security Policy",
              "stops there, before ssh or any folder changes"):
        assert s in flat, s
    assert "KbdInteractiveAuthentication no`" not in flat
    t = (ROOT / "docs" / "INSTALL_SLOTS.md").read_text(encoding="utf-8")
    sec = t[t.index("**Hardening (v0.181.351).**"):t.index("**A Windows slot given to another user")]
    flat = " ".join(sec.split())
    for s in ('`AllowUsers "<admin>" "<lanes account>"`', "`PasswordAuthentication no`",
              "account-check.ps1 -User <name>", "`admin: <group>`", "lanes-key.txt",
              "studio-slot\\admin-secrets", "no DELETE and no WRITE_DAC", "`/L`", "`n.n.n`",
              "--ignore-scripts", "Known:", "ssh-keygen -lf", "stays off through installer runs",
              # review
              "`ChallengeResponseAuthentication no`", "`sshd -T -C user=<account>,host=localhost,addr=127.0.0.1`",
              "(`ssh_user`, the slot's ssh user on Access -> Machines)", "Storage Replica Administrators",
              "`admin: right <name>`", "`LsaEnumerateAccountRights`", "exactly one line",
              "**Never an empty folder.**", "`.foundry-keep`", "**No hard links.**",
              "refuses a `state` folder that is a link", "`settings.lanes_user`",
              "the old slot key was readable by the lanes account", "`<root>/../secrets`",
              "a link the account makes in the moment between them is not seen"):
        assert s in flat, s


# ------------------------------------------------------------------------- parsers

@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("script", ["install/slot.ps1", "contrib/studio-slot/windows/account-check.ps1"])
def test_both_powershells_parse_the_scripts(shell, script):
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "$e=$null; [void][System.Management.Automation.Language.Parser]::"
                        f"ParseFile('{ROOT / script}',[ref]$null,[ref]$e); "
                        "if ($e) { $e | % { $_.Message } }; $e.Count"],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.strip().splitlines()[-1] == "0", r.stdout + r.stderr
