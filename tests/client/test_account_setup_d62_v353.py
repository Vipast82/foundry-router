"""v0.181.353 (D62 part 1): a Windows slot's accounts set up again in fresh profiles.

account-setup.ps1 runs here through its own functions, cut from the script text and run with
-File under pwsh and Windows PowerShell 5.1 against temp folders; what touches the system
(elevation, owners and ACLs, accounts, scheduled tasks, the HKLM mark) is replaced by
stand-ins defined after them that record their arguments. Nothing here changes an account, an
ACL, the registry or a task. foundry-slot runs under Git bash with stand-ins for PowerShell,
python and slot-secrets (tests/client/test_windows_foundry_slot_w3a_v346.py's fixture); its
reseed runs account-setup -IfDue after the settings pull. slot-checkout and push-check put the
admin-owned Rokit and the lanes account's Rokit home (outside the profile) first on PATH.
`foundry_client workstation settings --force-all` runs through the CLI's main."""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.client.test_windows_foundry_slot_w3a_v346 import (  # noqa: F401
    BASH, ROOT, WIN_DIR, _as_lanes, _me, _posix, _write, needs_bash, relay, slot)

SCRIPT = WIN_DIR / "account-setup.ps1"
PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]
needs_ps = pytest.mark.skipif(not SHELLS, reason="no PowerShell")
MAIN = "# ------------------------------------------------------------------ the main flow"
LANES_SID = "S-1-5-21-1111-2222-3333-1002"
STUDIO_SID = "S-1-5-21-1111-2222-3333-1003"
# test values only (never a real key): they must never be printed
KILO_KEY = "fnd_testkilo353_value_0001"
OC_KEY = "fnd_testoc353_value_0002"
PW_RX = re.compile(r"^[A-Za-z0-9_-]{32}$")


def _parts():
    s = SCRIPT.read_text(encoding="utf-8")
    head = s[s.index('$ErrorActionPreference = "Stop"'):s.index(MAIN)]
    return s, head, s[s.index(MAIN):]


def _q(p) -> str:
    return "'" + str(p).replace("'", "''") + "'"


def _junction(link, target):
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True,
                       text=True)
    if r.returncode != 0:
        pytest.skip("cannot make a junction here: " + r.stdout + r.stderr)


# the system's parts replaced (after the script's own definitions): each records what it got
STUBS = r'''
function Rec([string]$t) { [IO.File]::AppendAllText($Log, $t + "`n") }
function Test-Elevated { $true }
function Test-SetupDue { Test-Path -LiteralPath $Mark }
function Clear-SetupDue { Rec "clear"; Remove-Item -LiteralPath $Mark -Force -ErrorAction SilentlyContinue }
function Get-OwnerSid([string]$Path) {
    if ($BadOwner -and $Path -like $BadOwner) { return "S-1-5-21-9-9-9-1001" }
    return "S-1-5-32-544"
}
function Get-WriterSids([string]$Path) {
    $o = @("S-1-5-32-544", "S-1-5-18", "S-1-3-0")
    if ($BadWriter -and $Path -like $BadWriter) { $o += "S-1-5-32-545" }
    return $o
}
function Get-AccountSid([string]$Name) { return [string]$Sids[$Name] }
function Invoke-Icacls([string[]]$A) { Rec ("icacls " + ($A -join " ") + " | exists=" + (Test-Path -LiteralPath $A[0])) }
function Invoke-AsAccount([hashtable]$Acct, [string[]]$PyArgs, [string]$Exe = "") {
    if ($Exe) {
        # a program as the account (Windows PowerShell for its Rokit environment, git)
        Rec ("run " + $Acct.Full + " " + $Acct.Sid + " :: " + $Exe + " :: " + ($PyArgs -join " "))
        if ($Exe -like "*powershell.exe") { return [int64]$AsRc["rokit"] }
        return [int64]$AsRc["git"]
    }
    $f = $PyArgs[[Array]::IndexOf($PyArgs, "--settings") + 1]
    Copy-Item -LiteralPath $f -Destination (Join-Path $Got ($Acct.Name + ".json"))
    Rec ("as " + $Acct.Full + " " + $Acct.Sid + " :: " + ($PyArgs -join " ") + " | py=" + $py + " app=" + $app)
    return [int64]$AsRc[$Acct.Name]
}
function Start-LanesClient { Rec "start" }
# v0.181.354 (D62): the lanes key helper (python -m foundry_client.slot_lanes_key) replaced: it
# writes a test value (never a real key) to the file it is given, or fails with $LkRc
if ($null -eq $LkRc) { $LkRc = 0 }
if (-not $LkValue) { $LkValue = "fnd_testlanes354_value_0000001" }
function Invoke-LanesKeyHelper([string]$Out) {
    Rec ("lanes-key " + $Out)
    if ($LkRc -ne 0) { return @{ Rc = $LkRc; Text = "slot_lanes_key: the router gave no lanes key: a test" } }
    [IO.File]::WriteAllText($Out, $LkValue)
    return @{ Rc = 0; Text = "slot_lanes_key: a new lanes key written (slot-2-lanes for slotlanes)" }
}
function Get-AccountEnabled([string]$Sid) { return ($Disabled -notcontains $Sid) }
function Find-Git { return $GitExe }
function Get-KeptTask([string]$Name) {
    if ($NoTask -eq $Name) { return $null }
    $who = "slotlanes"
    if ($Name -eq "Foundry Studio client") { $who = "$env:COMPUTERNAME\slotstudio" }
    if ($TaskUser[$Name]) { $who = $TaskUser[$Name] }
    $exe = Join-Path $venv "Scripts\pythonw.exe"
    if ($TaskExe[$Name]) { $exe = $TaskExe[$Name] }
    $lt = "S4U"
    if ($Name -eq "Foundry Studio client") { $lt = "Interactive" }
    if ($TaskLogon.ContainsKey($Name)) { $lt = $TaskLogon[$Name] }
    $arg = "-m foundry_client run --headless"
    if ($TaskArgs.ContainsKey($Name)) { $arg = $TaskArgs[$Name] }
    $dir = $app
    if ($TaskDir.ContainsKey($Name)) { $dir = $TaskDir[$Name] }
    return [pscustomobject]@{ Principal = [pscustomobject]@{ UserId = $who; LogonType = $lt }; Actions = @([pscustomobject]@{ Execute = $exe; Arguments = $arg; WorkingDirectory = $dir }) }
}
'''


def _layout(tmp_path, studio=True, place="STUDIO_OPEN='roblox-studio:1+launchmode:edit+task:EditPlace+placeId:4242+universeId:99'\nROJO_NEVER_PLACE_IDS='11'\n"):
    root = tmp_path / "Foundry"
    spec = root / "studio-slot" / "account-setup"
    spec.mkdir(parents=True)
    (root / "secrets").mkdir()
    adm = root / "studio-slot" / "admin-secrets"
    adm.mkdir()
    (adm / "foundry_key_kilo.txt").write_text(KILO_KEY + "\n", encoding="utf-8")
    (adm / "foundry_key_opencode.txt").write_text(OC_KEY, encoding="utf-8")
    (root / "venv" / "Scripts").mkdir(parents=True)
    (root / "venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
    (root / "app").mkdir()
    lanes = {"client": {"backend_url": "http://10.0.0.2:11435", "secret_store": "file",
                        "secrets_file": str(root / "secrets" / "lane" / "client-secrets.json")},
             "lane": {"enabled": True, "root": "C:/Foundry/lanes", "listen": "127.0.0.1"},
             "components": {"kilo": {"enabled": True, "port": 4096,
                                     "secrets": ["KILO_SERVER_PASSWORD", "FOUNDRY_KEY_KILO"]},
                            "rojo": {"enabled": True, "port": 34872,
                                     "project": "C:/Foundry/studio-slot/work/Crash"}}}
    # PowerShell writes its JSON with a BOM sometimes: kept as text, handed on as it is
    (spec / "lanes.json").write_text(json.dumps(lanes, indent=2), encoding="utf-8")
    studio_doc = {"client": {"backend_url": "http://10.0.0.2:11435", "api_port": 47812},
                  "lane": {"enabled": False},
                  "components": {"kilo": {"enabled": False}, "rojo": {"enabled": False}},
                  "studio": {"mcp_relay": True, "mcp_relay_reader": LANES_SID,
                             "idle_minutes": 0, "title_match": "[SLOT-"}}
    accounts = {"lanes_user": "slotlanes", "lanes_sid": LANES_SID,
                "studio_user": "slotstudio" if studio else "", "studio_sid": STUDIO_SID if studio else "",
                "venv": str(root / "venv"), "app": str(root / "app")}
    if studio:
        (spec / "studio.json").write_text(json.dumps(studio_doc), encoding="utf-8")
    (spec / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
    home = tmp_path / "admin-home"
    home.mkdir()
    (home / "slot.env").write_text(place, encoding="utf-8")
    return {"root": root, "spec": spec, "slot_env": home / "slot.env", "lanes": lanes,
            "studio": studio_doc}


def _ps_map(d):
    return "@{ " + "; ".join(f"{_q(k)} = {_q(v)}" for k, v in d.items()) + " }"


GIT = "C:\\Program Files\\Git\\cmd\\git.exe"


def _run(shell, tmp_path, lay, if_due=True, mark=True, bad_owner="", bad_writer="", rc=None,
         sids=None, root=None, disabled=(), git=GIT, no_task="", task_user=None, task_exe=None,
         task_logon=None, task_args=None, task_dir=None):
    logs = tmp_path / "rec"
    if logs.exists():
        shutil.rmtree(logs)
    got = logs / "got"
    got.mkdir(parents=True)
    log = logs / "log.txt"
    log.write_text("", encoding="utf-8")
    m = tmp_path / "mark"
    if mark:
        m.write_text("1", encoding="utf-8")
    elif m.exists():
        m.unlink()
    rc = {"slotlanes": 10, "slotstudio": 0, "rokit": 0, "git": 0, **(rc or {})}
    sids = sids or {"slotlanes": LANES_SID, "slotstudio": STUDIO_SID}
    _s, head, main = _parts()
    pre = (f"$Root = {_q(root or lay['root'])}\n$IfDue = ${str(bool(if_due)).lower()}\n"
           f"$SlotEnv = {_q(lay['slot_env'])}\n$Log = {_q(log)}\n$Got = {_q(got)}\n"
           f"$Mark = {_q(m)}\n$BadOwner = {_q(bad_owner)}\n$BadWriter = {_q(bad_writer)}\n"
           "$AsRc = @{ " + "; ".join(f"{k} = {v}" for k, v in rc.items()) + " }\n"
           "$Sids = @{ " + "; ".join(f"{k} = {_q(v)}" for k, v in sids.items()) + " }\n"
           "$Disabled = @(" + ", ".join(_q(x) for x in disabled) + ")\n"
           f"$GitExe = {_q(git)}\n$NoTask = {_q(no_task)}\n"
           f"$TaskUser = {_ps_map(task_user or {})}\n$TaskExe = {_ps_map(task_exe or {})}\n"
           f"$TaskLogon = {_ps_map(task_logon or {})}\n$TaskArgs = {_ps_map(task_args or {})}\n"
           f"$TaskDir = {_ps_map(task_dir or {})}\n")
    script = tmp_path / "t.ps1"
    script.write_text(pre + head + STUBS + main, encoding="utf-8")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(script)], capture_output=True, text=True, timeout=180)
    return r, log.read_text(encoding="utf-8").splitlines(), got


def _secrets(lay):
    f = lay["root"] / "secrets" / "lane" / "client-secrets.json"
    return json.loads(f.read_text(encoding="utf-8-sig"))["foundry-client"] if f.exists() else None


# ------------------------------------------------------------------ account-setup.ps1

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_account_setup_sets_both_accounts_up_again(tmp_path, shell):
    lay = _layout(tmp_path)
    r, log, got = _run(shell, tmp_path, lay)
    out = r.stdout.splitlines()
    assert r.returncode == 0 and out[-1] == "account-setup: done", r.stdout + r.stderr
    # the lanes account's client secrets: new server passwords (24 random bytes, base64url),
    # the Foundry keys from the admin's own pull
    sec = _secrets(lay)
    assert set(sec) == {"KILO_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD", "FOUNDRY_KEY_KILO",
                        "FOUNDRY_KEY_OPENCODE"}
    for k in ("KILO_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD"):
        assert PW_RX.match(sec[k]), sec[k]
        assert len(base64.urlsafe_b64decode(sec[k] + "=" * (-len(sec[k]) % 4))) == 24
    assert sec["KILO_SERVER_PASSWORD"] != sec["OPENCODE_SERVER_PASSWORD"]
    assert sec["FOUNDRY_KEY_KILO"] == KILO_KEY and sec["FOUNDRY_KEY_OPENCODE"] == OC_KEY
    # no secret is ever printed
    for v in sec.values():
        assert v not in r.stdout + r.stderr
    # staged admin-only in a new folder of the root (the lanes account: Modify), then moved;
    # first (review fix 2, round 2) the remade lane folder's .foundry-keep, as the installer's
    # Set-KeepFile writes it: owner administrators, nothing inherited, Users read
    root = str(lay["root"])
    ic = [x for x in log if x.startswith("icacls ")]
    # v0.181.354 (D62): then the lanes key's staging folder and its move (4 more)
    assert len(ic) == 10, log
    keep = lay["root"] / "secrets" / "lane" / ".foundry-keep"
    for i, name, also in ((0, ".foundry-keep", "*S-1-5-32-545:(R)"),
                          (3, "client-secrets.json", f"*{LANES_SID}:(M)")):
        stage = ic[i].split()[1]
        assert re.fullmatch(re.escape(root) + r"\\\.new-[0-9a-f]{32}", stage), ic[i]
        assert ic[i] == (f"icacls {stage} /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F "
                         "*S-1-5-18:(OI)(CI)F /L | exists=True")
        assert ic[i + 1] == f"icacls {stage}\\{name} /setowner *S-1-5-32-544 /L | exists=True"
        assert ic[i + 2] == (f"icacls {stage}\\{name} /inheritance:r /grant:r "
                             f"*S-1-5-32-544:(F) *S-1-5-18:(F) {also} /L | exists=True")
    assert ic[0].split()[1] != ic[3].split()[1]
    assert keep.read_text(encoding="utf-8") == ("Foundry keeps this folder from being empty "
                                                "(install\\slot.ps1, v0.181.351). Do not remove it.\n")
    assert not [p for p in lay["root"].iterdir() if p.name.startswith(".new-")]
    # each account's client.toml written as it, every key forced; lanes first, then Studio,
    # then the lanes client started, then the mark cleared
    order = [x.split(" ")[0] for x in log if not x.startswith("icacls ")]
    assert order == ["lanes-key", "run", "run", "as", "as", "start", "clear"], log
    # first, as the lanes account: its Rokit environment (Windows PowerShell by its full path,
    # a fixed command from -Root), then its git's trust of C:/Foundry/* (git by its full path)
    runs = [x for x in log if x.startswith("run ")]
    who, exe, args = runs[0][4:].split(" :: ")
    assert who.endswith(f"\\slotlanes {LANES_SID}")
    assert exe.lower().endswith("\\system32\\windowspowershell\\v1.0\\powershell.exe"), exe
    assert args.split(" ")[:3] == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
    cmd = base64.b64decode(args.split(" ")[3]).decode("utf-16-le")
    assert f"$h = '{root}\\studio-slot\\rokit'" in cmd and f"'{root}\\tools'" in cmd
    assert cmd.count("'User'") == 3 and "Get-Content" not in cmd and "ReadAll" not in cmd
    who, exe, args = runs[1][4:].split(" :: ")
    assert who.endswith(f"\\slotlanes {LANES_SID}") and exe == GIT
    assert args == "config --global --replace-all safe.directory C:/Foundry/* ^C:/Foundry/\\*$"
    assert "account-setup: slotlanes's git trusts C:/Foundry/*" in out
    assert (f"account-setup: slotlanes's ROKIT_ROOT is {root}\\studio-slot\\rokit; its Path starts "
            f"with its bin and {root}\\tools") in out
    setup = lay["root"] / "studio-slot" / "setup"
    as_lines = [x for x in log if x.startswith("as ")]
    for line, name, sid in ((as_lines[0], "slotlanes", LANES_SID),
                            (as_lines[1], "slotstudio", STUDIO_SID)):
        who, rest = line[3:].split(" :: ")
        assert who.endswith(f"\\{name} {sid}"), line
        args, where = rest.split(" | ")
        assert args == (f"-m foundry_client workstation settings --settings "
                        f"{setup}\\{name}-client-settings.json --report-change --force-all")
        assert where == f"py={lay['root']}\\venv\\Scripts\\python.exe app={lay['root']}\\app"
    # the lanes account's document exactly as the installer recorded it
    assert (got / "slotlanes.json").read_text(encoding="utf-8") == \
        (lay["spec"] / "lanes.json").read_text(encoding="utf-8")
    # the Studio account's: the installer's, with the new owner's place from the admin's pull
    sw = json.loads((got / "slotstudio.json").read_text(encoding="utf-8-sig"))
    want = json.loads(json.dumps(lay["studio"]))
    want["studio"].update(auto_reopen=True, place_id=4242, universe_id=99, never_place_ids=[11])
    assert sw == want
    # the settings files handed to the tasks are gone; the mark is cleared
    assert list(setup.iterdir()) == []
    assert not (tmp_path / "mark").exists()
    # again (a retry): new passwords, never the last ones
    first = sec
    lay["slot_env"].write_text("STUDIO_OPEN='roblox-studio:1+placeId:5+universeId:6'\n"
                               "ROJO_NEVER_PLACE_IDS='11 12'\n", encoding="utf-8")
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: done"
    # the keep file is there now: kept, not written again (only the secrets staged)
    ic = [x for x in log if x.startswith("icacls ")]
    assert len(ic) == 7 and all("client-secrets.json" in x for x in ic[1:3]), log
    assert all("lanes-key.txt" in x for x in ic[5:]), log
    assert keep.exists()
    sec = _secrets(lay)
    assert sec["KILO_SERVER_PASSWORD"] != first["KILO_SERVER_PASSWORD"]
    assert sec["OPENCODE_SERVER_PASSWORD"] != first["OPENCODE_SERVER_PASSWORD"]
    sw = json.loads((got / "slotstudio.json").read_text(encoding="utf-8-sig"))
    assert sw["studio"]["place_id"] == 5 and sw["studio"]["never_place_ids"] == [11, 12]


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_nothing_due_does_nothing(tmp_path, shell):
    lay = _layout(tmp_path)
    r, log, got = _run(shell, tmp_path, lay, mark=False)
    assert r.returncode == 0 and r.stdout.splitlines() == ["account-setup: nothing due"], r.stdout
    assert log == [] and _secrets(lay) is None
    assert not (lay["root"] / "studio-slot" / "setup").exists()
    # without -IfDue it sets the accounts up whatever the mark says
    r, log, got = _run(shell, tmp_path, lay, if_due=False, mark=False)
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: done", r.stdout
    assert _secrets(lay) is not None and "start" in log


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_failure_keeps_the_mark(tmp_path, shell):
    lay = _layout(tmp_path)
    for rc, why in (({"slotstudio": 1}, "writing slotstudio's client settings failed (exit 1;"),
                    ({"slotlanes": -1}, "writing slotlanes's client settings did not run (Task"),
                    ({"slotlanes": 2147942402},
                     "writing slotlanes's client settings did not run (0x80070002)")):
        r, log, got = _run(shell, tmp_path, lay, rc=rc)
        last = r.stdout.splitlines()[-1]
        assert r.returncode == 1 and last.startswith("account-setup: FAIL " + why), r.stdout
        # the mark stays (the next reseed runs it all again); the client is not started
        assert (tmp_path / "mark").exists() and "clear" not in log and "start" not in log
        assert list((lay["root"] / "studio-slot" / "setup").iterdir()) == []


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_no_place_in_the_pull_turns_the_reopen_off(tmp_path, shell):
    lay = _layout(tmp_path, place="FOUNDRY_URL=http://10.0.0.2:11435\n")
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: done", r.stdout
    assert any(x.startswith("account-setup: warning: the slot's router settings") and
               "name no place yet" in x for x in r.stdout.splitlines())
    # v0.181.354 (fix): the full setup's own warning keeps its form (only -PlaceOnly's is
    # "account-setup: place warning:")
    assert "place warning" not in r.stdout
    st = json.loads((got / "slotstudio.json").read_text(encoding="utf-8-sig"))["studio"]
    assert st["auto_reopen"] is False and "place_id" not in st and "universe_id" not in st
    # no pulled settings at all: the same
    lay["slot_env"].unlink()
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 0 and "name no place yet" in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_slot_without_a_studio_account_sets_up_the_lanes_account_only(tmp_path, shell):
    lay = _layout(tmp_path, studio=False)
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: done", r.stdout
    assert [x.split(" :: ")[0].rsplit("\\", 1)[-1] for x in log if x.startswith("as ")] == \
        [f"slotlanes {LANES_SID}"]
    # a Studio account named without its document (or a document without the account): refused
    (lay["spec"] / "studio.json").write_text("{}", encoding="utf-8")
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 1 and "studio.json in" in r.stdout and not log


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_record_must_be_admin_only_and_the_accounts_the_same(tmp_path, shell):
    lay = _layout(tmp_path)
    spec = lay["spec"]
    cases = [
        ({"bad_owner": "*accounts.json"}, "accounts.json is owned by S-1-5-21-9-9-9-1001"),
        ({"bad_owner": "*account-setup"}, "account-setup is owned by S-1-5-21-9-9-9-1001"),
        ({"bad_writer": "*studio.json"}, "studio.json may be changed by S-1-5-32-545"),
        ({"bad_writer": "*account-setup"}, "account-setup may be changed by S-1-5-32-545"),
        ({"sids": {"slotlanes": "S-1-5-21-1111-2222-3333-1999", "slotstudio": STUDIO_SID}},
         "the local account slotlanes is not the lanes account the installer set up"),
        ({"sids": {"slotlanes": LANES_SID}},
         "the local account slotstudio is not the Studio account the installer set up"),
    ]
    for kw, why in cases:
        r, log, got = _run(shell, tmp_path, lay, **kw)
        assert r.returncode == 1 and why in r.stdout.splitlines()[-1], (kw, r.stdout + r.stderr)
        assert log == [] and _secrets(lay) is None, kw
        assert (tmp_path / "mark").exists()
    # a file missing, or not JSON
    (spec / "lanes.json").rename(spec / "lanes.bak")
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 1 and "no " + str(spec / "lanes.json") in r.stdout and not log
    (spec / "lanes.bak").rename(spec / "lanes.json")
    (spec / "accounts.json").write_text("{not json", encoding="utf-8")
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 1 and "accounts.json is not JSON" in r.stdout and not log
    # the folder a link (a real junction in tmp_path: no ACL change)
    real = tmp_path / "real-spec"
    shutil.move(str(spec), str(real))
    _junction(spec, real)
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 1 and "account-setup is a link" in r.stdout and not log
    # a root that is no plain drive path
    r, log, got = _run(shell, tmp_path, lay, root="\\\\server\\share\\Foundry")
    assert r.returncode == 1 and "-Root takes a plain drive path" in r.stdout and not log


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_lane_folder_that_is_a_link_is_never_written_through(tmp_path, shell):
    lay = _layout(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _junction(lay["root"] / "secrets" / "lane", elsewhere)
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 1 and "lane is a link" in r.stdout.splitlines()[-1], r.stdout
    assert list(elsewhere.iterdir()) == [] and not [x for x in log if x.startswith("as ")]
    # no secrets folder at all: the installer's to make (with the lanes account's rights)
    os.rmdir(lay["root"] / "secrets" / "lane")
    os.rmdir(lay["root"] / "secrets")
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 1 and "the lanes account's secrets folder" in r.stdout
    # no Foundry key pulled yet: a warning, not a failure
    (lay["root"] / "secrets").mkdir()
    (lay["root"] / "studio-slot" / "admin-secrets" / "foundry_key_kilo.txt").unlink()
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 0, r.stdout
    # the exact prefix the coordinator records
    adm = lay["root"] / "studio-slot" / "admin-secrets"
    warn = [x for x in r.stdout.splitlines() if "foundry_key_kilo.txt" in x]
    assert warn == [f"account-setup: warning: no foundry_key_kilo.txt in {adm} yet (press Lanes: on "
                    "for the slot on Access -> Machines): the lanes account's client has no "
                    "FOUNDRY_KEY_KILO"], r.stdout
    assert "FOUNDRY_KEY_KILO" not in _secrets(lay)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_remade_lane_folder_gets_its_keep_file_first(tmp_path, shell):
    """Review fix 2 (round 2): studio-reset removed secrets\\lane (a junction): account-setup
    makes it again with its .foundry-keep in it (staged admin-only, Users read) before the
    client secrets; a lane folder that has one keeps it; a keep file that is a link stops the
    run before anything is written."""
    lay = _layout(tmp_path)
    lane = lay["root"] / "secrets" / "lane"
    assert not lane.exists()
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 0, r.stdout
    ic = [x for x in log if x.startswith("icacls ")]
    names = [x.split()[1].rsplit("\\", 1)[-1] for x in ic if "/setowner" in x]
    # v0.181.354 (D62): then the lanes key (in the slot folder)
    assert names == [".foundry-keep", "client-secrets.json", "lanes-key.txt"], log
    assert sorted(p.name for p in lane.iterdir()) == [".foundry-keep", "client-secrets.json"]
    # an existing lane folder without one (an older layout): it gets one too
    (lane / ".foundry-keep").unlink()
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 0 and (lane / ".foundry-keep").exists(), r.stdout
    assert [x for x in log if ".foundry-keep /setowner" in x], log
    # one already there: its text and file untouched
    (lane / ".foundry-keep").write_text("kept", encoding="utf-8")
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 0 and (lane / ".foundry-keep").read_text(encoding="utf-8") == "kept"
    assert not [x for x in log if ".foundry-keep" in x], log
    # a keep file that is a link: refused, nothing staged or written
    (lane / ".foundry-keep").unlink()
    (lane / "client-secrets.json").unlink()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _junction(lane / ".foundry-keep", elsewhere)
    r, log, got = _run(shell, tmp_path, lay)
    assert r.returncode == 1 and r.stdout.splitlines()[-1] == (
        f"account-setup: FAIL {lane}\\.foundry-keep is a link (junction or symbolic link): remove "
        "it, then let the coordinator try again"), r.stdout
    assert log == [] and _secrets(lay) is None and list(elsewhere.iterdir()) == []
    os.rmdir(lane / ".foundry-keep")


# the real Invoke-AsAccount and Start-LanesClient, with the task cmdlets replaced
TASKS = r'''
function Rec([string]$t) { [IO.File]::AppendAllText($Log, $t + "`n") }
function New-ScheduledTaskAction([string]$Execute, [string]$Argument, [string]$WorkingDirectory) { Rec "action $Execute|$Argument|$WorkingDirectory"; "act" }
function New-ScheduledTaskPrincipal([string]$UserId, [string]$LogonType, [string]$RunLevel) { Rec "principal $UserId|$LogonType|$RunLevel"; "prin" }
function New-ScheduledTaskSettingsSet { "set" }
function New-TimeSpan { "5m" }
function Register-ScheduledTask([string]$TaskName) { Rec "register $TaskName"; $global:Tn = $TaskName }
function Unregister-ScheduledTask([string]$TaskName) { Rec "unregister $TaskName" }
function Start-ScheduledTask([string]$TaskName) { Rec "start $TaskName"; if ($TaskName -eq "Foundry lanes client" -and $StartFails) { throw "the service is not available" } }
function Stop-ScheduledTask([string]$TaskName) { Rec "stop $TaskName" }
function Get-ScheduledTask([string]$TaskName) {
    if ($TaskName -eq "Foundry lanes client") { if ($LanesState) { return [pscustomobject]@{ State = $LanesState } } ; return $null }
    return [pscustomobject]@{ State = "Ready" }
}
function Get-ScheduledTaskInfo([string]$TaskName) { [pscustomobject]@{ LastRunTime = (Get-Date).AddSeconds(5); LastTaskResult = $TaskRc } }
function Start-Sleep { }
'''


def _tasks(shell, tmp_path, body, **v):
    _s, head, _m = _parts()
    log = tmp_path / "tasks.txt"
    log.write_text("", encoding="utf-8")
    setup = tmp_path / "setup"
    pre = (f"$Log = {_q(log)}\n$py = 'C:\\Foundry\\venv\\Scripts\\python.exe'\n"
           f"$app = 'C:\\Foundry\\app'\n$setupDir = {_q(setup)}\n"
           + "".join(f"${k} = {val}\n" for k, val in v.items()))
    script = tmp_path / "t.ps1"
    script.write_text(pre + head + TASKS + body, encoding="utf-8")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(script)], capture_output=True, text=True, timeout=180)
    return r, log.read_text(encoding="utf-8").splitlines(), setup


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_each_account_writes_its_own_settings_in_a_one_shot_s4u_task(tmp_path, shell):
    body = ("Write-AccountSettings @{ Name = 'slotlanes'; Full = 'PC\\slotlanes'; Sid = 'S-1-5-21-1-2-3-4' } '{\"a\": 1}'\n"
            "Say 'written'\n")
    r, log, setup = _tasks(shell, tmp_path, body, TaskRc="10")
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: written", r.stdout + r.stderr
    f = setup / "slotlanes-client-settings.json"
    assert log[0] == ("action C:\\Foundry\\venv\\Scripts\\python.exe|-P -m foundry_client workstation "
                      f"settings --settings {f} --report-change --force-all|C:\\Foundry\\app")
    assert log[1] == "principal PC\\slotlanes|S4U|Limited"
    tn = log[2].split(" ", 1)[1]
    assert re.fullmatch(r"Foundry setup [0-9a-f]{8}", tn), log
    assert log[3:] == [f"start {tn}", f"unregister {tn}"]
    assert not f.exists()                               # removed after
    r, log, setup = _tasks(shell, tmp_path, body, TaskRc="3")
    assert r.returncode == 1 and "writing slotlanes's client settings failed (exit 3;" in r.stdout
    assert log[-1].startswith("unregister ") and not f.exists()
    # a program in place of python (git, Windows PowerShell): its own arguments, no -P
    body = ("$rc = Invoke-AsAccount @{ Name = 'slotlanes'; Full = 'PC\\slotlanes' } "
            "@('config', '--global', 'safe.directory', 'C:/Foundry/*') 'C:\\Git\\cmd\\git.exe'\n"
            "Say \"rc $rc\"\n")
    r, log, setup = _tasks(shell, tmp_path, body, TaskRc="0")
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: rc 0", r.stdout + r.stderr
    assert log[0] == "action C:\\Git\\cmd\\git.exe|config --global safe.directory C:/Foundry/*|C:\\Foundry\\app"
    assert log[1] == "principal PC\\slotlanes|S4U|Limited"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_lanes_client_starts_with_its_new_settings(tmp_path, shell):
    body = "Start-LanesClient\nSay 'ok'\n"
    r, log, _ = _tasks(shell, tmp_path, body, LanesState="'Running'", StartFails="$false")
    assert r.returncode == 0, r.stdout + r.stderr
    assert log == ["stop Foundry lanes client", "start Foundry lanes client"]
    assert "stopped the lanes account's client" in r.stdout
    r, log, _ = _tasks(shell, tmp_path, body, LanesState="'Ready'", StartFails="$false")
    assert r.returncode == 0 and log == ["start Foundry lanes client"]
    r, log, _ = _tasks(shell, tmp_path, body, LanesState="''", StartFails="$false")
    assert r.returncode == 1 and "there is no task 'Foundry lanes client'" in r.stdout and log == []
    r, log, _ = _tasks(shell, tmp_path, body, LanesState="'Ready'", StartFails="$true")
    assert r.returncode == 1 and "the task 'Foundry lanes client' did not start" in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_real_script_refuses_to_run_unelevated(tmp_path, shell):
    """The script itself with -File: unelevated, the administrator check; elevated (a test run
    as an administrator), the missing record in tmp_path. Nothing on this PC changes."""
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(SCRIPT), "-Root", str(tmp_path / "Foundry")],
                       capture_output=True, text=True, timeout=120, input="")
    assert r.returncode == 1, r.stdout + r.stderr
    last = r.stdout.splitlines()[-1]
    assert last in ("account-setup: FAIL run it as the slot's administrator, elevated",
                    f"account-setup: FAIL no {tmp_path}\\Foundry\\studio-slot\\account-setup "
                    "(the installer's record of the accounts' setup): run install\\slot.ps1 on "
                    "this slot again (v0.181.353 or newer)"), r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_both_powershells_parse_account_setup(shell):
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "$e=$null; [void][System.Management.Automation.Language.Parser]::"
                        f"ParseFile('{SCRIPT}',[ref]$null,[ref]$e); "
                        "if ($e) { $e | % { $_.Message } }; $e.Count"],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.strip().splitlines()[-1] == "0", r.stdout + r.stderr


def test_account_setup_text():
    s, head, main = _parts()
    assert b"\r\n" not in SCRIPT.read_bytes()
    # its interface: -Root, -IfDue, the admin's pulled settings as a parameter with its default
    assert '[string]$Root = "C:\\Foundry"' in s and "[switch]$IfDue" in s
    assert '[string]$SlotEnv = (Join-Path $HOME ".config\\foundry-slot\\slot.env")' in s
    assert '$MarkKey = "HKLM:\\SOFTWARE\\Foundry\\StudioReset"' in head
    assert "-Name SetupDue" in head
    # every function is defined before the main flow (the tests replace the system's parts)
    assert "function " not in main
    for f in ("Test-Elevated", "Test-SetupDue", "Clear-SetupDue", "Get-OwnerSid", "Get-WriterSids",
              "Get-AccountSid", "Invoke-Icacls", "Invoke-AsAccount", "Start-LanesClient",
              "Write-Private", "New-Password", "Read-SlotPlace", "Get-AccountEnabled",
              "Get-KeptTask", "Assert-KeptTask", "Find-Git", "Get-RokitEnvCommand",
              "Set-LanesRokitEnv"):
        assert f"function {f}" in head, f
    # the order: elevated first, then the mark; the mark cleared last, after the start
    assert main.index("Test-Elevated") < main.index("Test-SetupDue") < main.index("Assert-AdminOnly")
    # the accounts enabled and the kept tasks checked before anything changes; the lanes
    # account's Rokit environment and git trust before its client settings
    assert main.index("Get-AccountEnabled") < main.index('Assert-KeptTask "Foundry lanes client"') \
        < main.index("Write-Private $storeFile") < main.index("Set-LanesRokitEnv $lanesAcct") \
        < main.index('"safe.directory"') < main.index("Write-AccountSettings $lanesAcct")
    # the lane folder's keep file before anything else goes in (review fix 2, round 2), with the
    # installer's Set-KeepFile text and rights
    assert main.index("New-Item -ItemType Directory -Path $laneDir") < main.index("Write-Private $keep") \
        < main.index("Write-Private $storeFile")
    keep_line = next(x for x in main.splitlines() if "Write-Private $keep" in x)
    inst = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    want = re.search(r'Write-Private \$f (".*") "S-1-5-32-545" "R"', inst).group(1)
    assert keep_line.strip() == f'Write-Private $keep {want} "S-1-5-32-545" "R"', keep_line
    # the kept tasks: the installer's logon types
    assert 'Assert-KeptTask "Foundry lanes client" $lanesAcct "S4U"' in main
    assert 'Assert-KeptTask "Foundry Studio client" $studioAcct "Interactive"' in main
    assert '-LogonType S4U' in inst and '-LogonType Interactive' in inst
    assert inst.count('-Argument "-m foundry_client run --headless" -WorkingDirectory $app') == 2
    assert main.index("Write-Private $storeFile") < main.index("Write-AccountSettings $lanesAcct") \
        < main.index("Write-AccountSettings $studioAcct") < main.index("Start-LanesClient") \
        < main.index("Clear-SetupDue") < main.index('Say "done"')
    # new passwords from the OS's generator, 24 bytes; settings from a folder the accounts read
    assert "RandomNumberGenerator" in head and "New-Object byte[] 24" in head
    assert re.search(r"(?<!never )Get-Random", s) is None
    assert '$setupDir = Join-Path $slotDir "setup"' in main
    assert "-LogonType S4U -RunLevel Limited" in head and '"--force-all"' in head
    # no lock of its own (foundry-slot's slot lock), said so
    assert "No lock of its own: foundry-slot runs it under the slot lock" in s
    # never a secret on the console: no value is written by Say, Write-Host or Write-Output
    assert "Write-Host" not in s and "Write-Output" not in s
    for line in s.splitlines():
        if "Say " in line:
            assert "$vals" not in line and "PASSWORD" not in line, line


# ------------------------------------------------------------------ workstation settings --force-all

def test_workstation_settings_force_all_overwrites_every_key_of_the_file(tmp_path, monkeypatch):
    import tomllib
    from foundry_client.__main__ import main
    cfg = tmp_path / "client.toml"
    cfg.write_text('[client]\nbackend_url = "http://old:11435"\napi_port = 47899\n'
                   '[components.kilo]\nenabled = false\nport = 5000\n'
                   '[components.coordinator]\nenabled = false\n'
                   '[studio]\nplace_id = 1\nnever_place_ids = [7, 8]\ntitle_match = "mine"\n',
                   encoding="utf-8")
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(cfg))
    want = tmp_path / "w.json"
    want.write_text(json.dumps({"client": {"backend_url": "http://new:11435"},
                                "workspace": {"game": str(tmp_path / "lanes")},
                                "components": {"kilo": {"enabled": True, "port": 4096},
                                               "coordinator": {"enabled": False},
                                               "supervisor": {"enabled": False}},
                                "studio": {"place_id": 4242, "never_place_ids": [11]}}),
                    encoding="utf-8")
    a = ["workstation", "settings", "--settings", str(want), "--report-change"]
    # without it, the edits stay (a list only gains entries)
    assert main(a) == 10
    got = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert got["client"]["backend_url"] == "http://old:11435" and got["studio"]["place_id"] == 1
    assert got["components"]["kilo"]["enabled"] is False and got["components"]["kilo"]["port"] == 5000
    assert got["studio"]["never_place_ids"] == [7, 8, 11]
    # with it, every key of the file takes its value (a list replaced); others stay
    assert main(a + ["--force-all"]) == 10
    got = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert got["client"]["backend_url"] == "http://new:11435" and got["client"]["api_port"] == 47899
    assert got["components"]["kilo"]["enabled"] is True and got["components"]["kilo"]["port"] == 4096
    assert got["studio"] == {**got["studio"], "place_id": 4242, "never_place_ids": [11],
                             "title_match": "mine"}
    assert main(a + ["--force-all"]) == 0                  # the same again: unchanged
    # a file that does not exist yet: all of it, as before
    cfg.unlink()
    assert main(a + ["--force-all"]) == 10
    got = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert got["studio"]["place_id"] == 4242 and got["client"]["backend_url"] == "http://new:11435"


# ------------------------------------------------------------------ foundry-slot reseed

def _setup_env(slot, tmp_path, studio=True):
    root = slot["root"]
    if studio:
        _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8") + "STUDIO_USER=slotstudio\n")
    lg = _posix(tmp_path / "logs")
    # v0.181.354 (D62): a new mirror's permissions and the slot key go to the fixture's stand-in
    ps = _write(tmp_path / "fakeps-setup", f'''#!/usr/bin/env bash
case "$*" in *" -Mirror "*|*" -WriteSlotKey"*|*" -PlaceOnly"*) exec bash "$FAKE_PS_BASE" "$@" ;; esac
printf '%s\\n' "$*" >> "{lg}/setup_args.log"
echo setup >> "{lg}/secrets.log"
case "${{FAKE_SETUP:-done}}" in
    done) printf 'account-setup: the record read\\r\\n'; printf 'noise \\033[2J line\\n'
          echo "account-setup: wrote C:\\Foundry\\secrets\\lane\\client-secrets.json"; echo "account-setup: done" ;;
    none) echo "account-setup: nothing due" ;;
    fail) echo "account-setup: the record read"; echo "account-setup: FAIL writing slotlanes's client settings failed (exit 1)"; exit 1 ;;
    odd) echo "account-setup: done"; echo "something else" ;;
    rc) echo "account-setup: done"; exit 4 ;;
esac
''')
    stub = _write(tmp_path / "account-setup.ps1", "# stand-in: the fake PowerShell answers\n")
    return {"FOUNDRY_POWERSHELL": _posix(ps), "FOUNDRY_ACCOUNT_SETUP": _posix(stub)}


@needs_bash
def test_the_reseed_sets_the_accounts_up_again_after_the_pull(slot, tmp_path):
    env = _setup_env(slot, tmp_path)
    root, log = slot["root"], slot["log"]
    r = slot["run"]("reseed", "--project", "other", "--game", "Other", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout.splitlines()
    # v0.181.354 (D62): then the Studio account's place (account-setup.ps1 -PlaceOnly)
    assert out[-4:] == ["account-setup: done",
                        "reseed: slotstudio and slotlanes set up again (fresh profiles)",
                        "account-setup: studio place written for slotstudio (place 4242)",
                        "reseed: ok project=other game=Other"]
    # its lines passed through (CRs and control characters gone), the others not
    assert "account-setup: the record read" in out and not any("noise" in x for x in out)
    assert not any("\r" in x or "\x1b" in x for x in out)
    args = log("setup_args.log")
    assert args == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                    f"{env['FOUNDRY_ACCOUNT_SETUP']} -Root {_posix(root)} -IfDue"]
    # after the settings pull (the place is the new owner's)
    assert log("secrets.log") == ["secrets other", "setup"]
    # nothing due: no "set up again" line
    r = slot["run"]("reseed", "--project", "other", "--game", "Other", FAKE_SETUP="none", **env)
    # v0.181.354 (D62): then the Studio account's place, on every reseed
    assert r.returncode == 0 and r.stdout.splitlines()[-3:] == [
        "account-setup: nothing due", "account-setup: studio place written for slotstudio (place 4242)",
        "reseed: ok project=other game=Other"]
    assert len(log("setup_args.log")) == 1


@needs_bash
def test_a_failed_setup_fails_the_reseed_and_a_retry_runs_it_again(slot, tmp_path):
    env = _setup_env(slot, tmp_path)
    root, log = slot["root"], slot["log"]
    for mode, why in (("fail", "account-setup rc 1: account-setup: FAIL writing slotlanes's "
                               "client settings failed (exit 1)"),
                      ("odd", "account-setup rc 0: something else"),
                      ("rc", "account-setup rc 4: account-setup: done")):
        r = slot["run"]("reseed", "--project", "other", "--game", "Other", FAKE_SETUP=mode, **env)
        assert r.returncode == 1, (mode, r.stdout + r.stderr)
        assert r.stderr.strip() == (f"foundry-slot: slotstudio and slotlanes were not set up again "
                                    f"({why}); the next reseed tries again"), r.stderr
        assert "reseed: ok" not in r.stdout and "set up again (fresh" not in r.stdout
    assert "account-setup: FAIL writing slotlanes's client settings failed (exit 1)" in \
        slot["run"]("reseed", "--project", "other", FAKE_SETUP="fail", **env).stdout
    log("setup_args.log")
    # a retry (no --signout: the reset was done) runs it again; it is done this time
    r = slot["run"]("reseed", "--project", "other", "--game", "Other", **env)
    assert r.returncode == 0 and "reseed: slotstudio and slotlanes set up again (fresh profiles)" \
        in r.stdout
    assert len(log("setup_args.log")) == 1


@needs_bash
def test_the_setup_script_is_needed_and_run_only_with_both_accounts(slot, tmp_path):
    root, log = slot["root"], slot["log"]
    # no STUDIO_USER (the fixture's slot.env): never run, even with no script at all (a game
    # whose mirror is there: v0.181.354, a new mirror needs the script for its permissions)
    env = _setup_env(slot, tmp_path, studio=False)
    r = slot["run"]("reseed", "--project", "other", "--game", "Crash",
                    **{**env, "FOUNDRY_ACCOUNT_SETUP": _posix(tmp_path / "none.ps1")})
    assert r.returncode == 0 and not log("setup_args.log"), r.stdout + r.stderr
    assert "account-setup" not in r.stdout
    # both accounts and no script: the slot's scripts are older; nothing changes
    env = _setup_env(slot, tmp_path)
    before = (root / "slot.env").read_text(encoding="utf-8")
    (root / "state" / ".reseeded").unlink()
    r = slot["run"]("reseed", "--project", "crash", "--game", "Crash",
                    **{**env, "FOUNDRY_ACCOUNT_SETUP": _posix(tmp_path / "none.ps1")})
    assert r.returncode == 1 and ("run install\\slot.ps1 on this slot again (v0.181.353 or newer)"
                                  in r.stderr) and "scripts are older" in r.stderr, r.stderr
    assert (root / "slot.env").read_text(encoding="utf-8") == before
    assert not (root / "state" / ".reseeded").exists() and not log("setup_args.log")
    # the default path is the slot's bin
    fs = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    assert 'setup="${FOUNDRY_ACCOUNT_SETUP:-C:/Foundry/bin/account-setup.ps1}"' in fs


@needs_bash
def test_the_root_the_elevated_scripts_get_has_no_trailing_slash(slot, tmp_path):
    """B-14: a slot root given as C:/Foundry/studio-slot/ is C:/Foundry for the reset and the
    setup (it was C:/Foundry/studio-slot/, so the reset looked for studio-slot/studio-slot)."""
    old = slot["root"]
    froot = tmp_path / "F"
    froot.mkdir()
    new = froot / "studio-slot"
    shutil.move(str(old), str(new))
    env = _setup_env({"root": new}, tmp_path)
    lg = _posix(tmp_path / "logs")
    reset = _write(tmp_path / "fakeps-both", f'''#!/usr/bin/env bash
case "$*" in *account-setup*) exec bash "{env['FOUNDRY_POWERSHELL']}" "$@" ;; esac
printf '%s\\n' "$*" >> "{lg}/reset_args.log"
IFS= read -r line
echo "studio password: set for slotstudio"; echo "studio-reset: signed out"
''')
    r = slot["run"]("reseed", "--project", "other", "--signout",
                    _input="Abcd-Efgh-2345-Jkmn-Pqrs\n0123456789abcdef\n-\n",
                    **{**env, "FOUNDRY_POWERSHELL": _posix(reset),
                       "FOUNDRY_STUDIO_RESET": _posix(WIN_DIR / "studio-reset.ps1"),
                       "FOUNDRY_SLOT_ROOT": _posix(new) + "/"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert slot["log"]("reset_args.log")[0].endswith(f" -Root {_posix(froot)}")
    assert slot["log"]("setup_args.log")[0].endswith(f" -Root {_posix(froot)} -IfDue")


# ------------------------------------------------------------------ Rokit outside the profile

ROKIT_ROOT = "C:/Foundry/studio-slot/rokit"
PATH_HEAD = "/c/Foundry/studio-slot/rokit/bin:/c/Foundry/tools:"


@needs_bash
def test_push_check_runs_with_the_slots_rokit(slot, tmp_path):
    root = slot["root"]
    _as_lanes(root, _me())
    (root / "work" / "Crash" / ".git").mkdir(parents=True)
    lg = _posix(tmp_path / "logs")
    wrap = _write(tmp_path / "fakepy-rokit", f'''#!/usr/bin/env bash
case " $* " in *" foundry_coordinator.projects.roblox.studio_gate "*)
    printf '%s|%s\\n' "${{ROKIT_ROOT:-}}" "$PATH" >> "{lg}/rokit.log" ;; esac
exec bash "{slot['env']['FOUNDRY_PY']}" "$@"
''')
    r = slot["run"]("push-check", "--place-id", "333", FOUNDRY_PY=_posix(wrap))
    assert r.returncode == 0, r.stdout + r.stderr
    got = slot["log"]("rokit.log")
    assert got, r.stdout
    rr, path = got[0].split("|", 1)
    assert rr == ROKIT_ROOT and path.startswith(PATH_HEAD), got[0]
    assert "home/.rokit" not in path                     # never the account's profile ($HOME)
    fs = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    assert "$HOME/.rokit" not in fs


@needs_bash
def test_slot_checkout_installs_the_toolchain_with_the_slots_rokit(slot, tmp_path):
    root, log = slot["root"], slot["log"]
    src = tmp_path / "src"
    _write(src / "rokit.toml", "[tools]\nrojo = \"rojo-rbx/rojo@7.4.4\"\n")
    subprocess.run(["git", "add", "-A"], cwd=src, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "2"],
                   cwd=src, check=True)
    subprocess.run(["git", "push", "-q", str(root / "Crash.git"), "HEAD:refs/heads/slot/T1"],
                   cwd=src, check=True)
    (root / "relay").mkdir()
    _write(root / "relay" / "mcp-relay.json", "{}")
    lg = _posix(tmp_path / "logs")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    _write(fakebin / "rokit", f'''#!/usr/bin/env bash
printf '%s|%s|%s\\n' "$*" "${{ROKIT_ROOT:-}}" "$PATH" >> "{lg}/rokit.log"
''')
    fr = _write(tmp_path / "fake-reopen", "#!/usr/bin/env bash\necho reopened\n")
    e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
    e["PATH"] = str(fakebin) + os.pathsep + e.get("PATH", "")
    env = {**e, **slot["env"], "FOUNDRY_STUDIO_REOPEN": _posix(fr), "FOUNDRY_SLOT_NAP": "0",
           "FOUNDRY_MCP_RELAY_FILE": _posix(root / "relay" / "mcp-relay.json")}
    r = subprocess.run([BASH, str(WIN_DIR / "slot-checkout"), "slot/T1"], capture_output=True,
                       text=True, env=env, timeout=180)
    assert r.returncode == 0 and r.stdout.strip().endswith(" OK (first checkout)"), r.stdout + r.stderr
    got = log("rokit.log")
    assert [x.split("|")[0] for x in got] == ["self-install", "install --no-trust-check"], got
    for x in got:
        _a, rr, path = x.split("|", 2)
        assert rr == ROKIT_ROOT and path.startswith(PATH_HEAD) and "home/.rokit" not in path, x
    sc = (WIN_DIR / "slot-checkout").read_text(encoding="utf-8")
    assert "$HOME/.rokit" not in sc


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_lanes_accounts_rokit_environment_command(tmp_path, shell):
    """Review fix 1a: the command the lanes account runs, made from -Root (a quote in it stays a
    quote), run here with its 'User' target swapped for 'Process' (this test's own process
    only): ROKIT_ROOT set; the Path starts with the Rokit home's bin and <Root>\\tools, added
    when missing, its other entries kept in their order, no duplicates; a second run the same."""
    _s, head, _m = _parts()
    root = "C:\\T\\O'Neil"
    home_bin, tools = root + "\\studio-slot\\rokit\\bin", root + "\\tools"
    want = f"{home_bin};{tools};C:\\a;C:\\b"
    script = tmp_path / "t.ps1"

    def run(path):
        script.write_text(head + (
            f"$c = Get-RokitEnvCommand {_q(root)}\n"
            "if (([regex]::Matches($c, \"'User'\")).Count -ne 3) { throw 'not all User' }\n"
            "$c = $c.Replace(\"'User'\", \"'Process'\").Replace('    exit 0', "
            "'    [Console]::Out.WriteLine(''R='' + $env:ROKIT_ROOT); [Console]::Out.WriteLine(''P='' + $env:Path); exit 0')\n"
            "$f = Join-Path $PSScriptRoot 'cmd.ps1'\n"
            "[IO.File]::WriteAllText($f, $c)\n"
            f"$env:Path = {_q(path)}\n"
            "& $f\n"), encoding="utf-8")
        r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-File", str(script)], capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        return dict(x.split("=", 1) for x in r.stdout.splitlines() if x[:2] in ("R=", "P="))
    got = run(f"C:\\a;{tools}\\;C:\\b;c:\\A;;{home_bin.lower()}")
    assert got["R"] == root + "\\studio-slot\\rokit"
    assert got["P"] == want, got
    assert run(want)["P"] == want                          # already there: unchanged


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_lanes_accounts_environment_and_git_failures(tmp_path, shell):
    lay = _layout(tmp_path)
    # its Rokit environment not set: a failure, nothing written as the accounts, the mark stays
    for rc, why in ((1, "setting slotlanes's ROKIT_ROOT and Path failed (exit 1)"),
                    (-1, "setting slotlanes's ROKIT_ROOT and Path did not run (Task Scheduler")):
        r, log, got = _run(shell, tmp_path, lay, rc={"rokit": rc})
        assert r.returncode == 1 and r.stdout.splitlines()[-1].startswith(
            "account-setup: FAIL " + why), r.stdout
        assert not [x for x in log if x.startswith("as ")] and "clear" not in log
        assert (tmp_path / "mark").exists()
    # git's trust: a warning, not a failure (as the installer's was)
    r, log, got = _run(shell, tmp_path, lay, rc={"git": 128})
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: done", r.stdout
    assert any(x.startswith("account-setup: warning: slotlanes's git did not trust C:/Foundry/* "
                            "(exit 128:") for x in r.stdout.splitlines()), r.stdout
    r, log, got = _run(shell, tmp_path, lay, git="")
    assert r.returncode == 0 and "account-setup: warning: git was not found" in r.stdout
    assert len([x for x in log if x.startswith("run ")]) == 1


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_disabled_account_is_named(tmp_path, shell):
    lay = _layout(tmp_path)
    for sid, name in ((STUDIO_SID, "slotstudio"), (LANES_SID, "slotlanes")):
        r, log, got = _run(shell, tmp_path, lay, disabled=[sid])
        assert r.returncode == 1 and r.stdout.splitlines()[-1] == (
            f"account-setup: FAIL {name} is disabled (an administrator turned it off): enable it, "
            "then reseed again"), r.stdout
        assert "batch job" not in r.stdout and log == [] and _secrets(lay) is None


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_kept_tasks_must_be_the_installers(tmp_path, shell):
    lay = _layout(tmp_path)
    venv = lay["root"] / "venv"
    bad = [({"no_task": "Foundry lanes client"},
            "there is no task 'Foundry lanes client' in Task Scheduler's root folder: run "
            "install\\slot.ps1 on this slot again"),
           ({"task_user": {"Foundry lanes client": "someoneelse"}},
            "the task 'Foundry lanes client' runs as 'someoneelse', not slotlanes: run "
            "install\\slot.ps1 on this slot again"),
           ({"task_user": {"Foundry Studio client": "slotlanes"}},
            "the task 'Foundry Studio client' runs as 'slotlanes', not slotstudio"),
           ({"task_exe": {"Foundry Studio client": "C:\\Users\\slotstudio\\python.exe"}},
            "the task 'Foundry Studio client' runs 'C:\\Users\\slotstudio\\python.exe', not the "
            "Foundry venv's python"),
           ({"task_exe": {"Foundry lanes client": str(venv / "Scripts" / "pythonw.exe.bak")}},
            "the task 'Foundry lanes client' runs '"),
           # review fix 1 (round 2): the logon type, arguments and folder install\slot.ps1 gives
           ({"task_logon": {"Foundry lanes client": "Interactive"}},
            "the task 'Foundry lanes client' logs on as 'Interactive', not S4U: run "
            "install\\slot.ps1 on this slot again"),
           ({"task_logon": {"Foundry lanes client": "Password"}},
            "the task 'Foundry lanes client' logs on as 'Password', not S4U"),
           ({"task_logon": {"Foundry Studio client": "S4U"}},
            "the task 'Foundry Studio client' logs on as 'S4U', not Interactive"),
           ({"task_logon": {"Foundry Studio client": ""}},
            "the task 'Foundry Studio client' logs on as '', not Interactive"),
           ({"task_args": {"Foundry lanes client": "-m foundry_client run"}},
            "the task 'Foundry lanes client' runs the venv's python with '-m foundry_client run', "
            "not '-m foundry_client run --headless': run install\\slot.ps1 on this slot again"),
           ({"task_args": {"Foundry lanes client": "-m foundry_client run --headless --x"}},
            "the task 'Foundry lanes client' runs the venv's python with "
            "'-m foundry_client run --headless --x'"),
           ({"task_args": {"Foundry Studio client": "-c print(1)"}},
            "the task 'Foundry Studio client' runs the venv's python with '-c print(1)'"),
           ({"task_args": {"Foundry Studio client": "-M foundry_client run --headless"}},
            "the task 'Foundry Studio client' runs the venv's python with '-M foundry_client"),
           ({"task_args": {"Foundry lanes client": ""}},
            "the task 'Foundry lanes client' runs the venv's python with '', not"),
           ({"task_dir": {"Foundry lanes client": "C:\\Users\\slotlanes"}},
            "the task 'Foundry lanes client' starts in 'C:\\Users\\slotlanes', not "
            + str(lay["root"] / "app") + ": run install\\slot.ps1 on this slot again"),
           ({"task_dir": {"Foundry Studio client": str(lay["root"])}},
            "the task 'Foundry Studio client' starts in '" + str(lay["root"]) + "', not "),
           ({"task_dir": {"Foundry Studio client": ""}},
            "the task 'Foundry Studio client' starts in '', not ")]
    for kw, why in bad:
        r, log, got = _run(shell, tmp_path, lay, **kw)
        assert r.returncode == 1 and why in r.stdout.splitlines()[-1], (kw, r.stdout)
        assert log == [] and _secrets(lay) is None
    # by SID, and the venv's python.exe: the installer's still
    r, log, got = _run(shell, tmp_path, lay, task_user={"Foundry lanes client": LANES_SID},
                       task_exe={"Foundry Studio client": str(venv / "Scripts" / "python.exe")})
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: done", r.stdout
    # the installer's form exactly (as the stub gives it), and its folder with a trailing
    # backslash or in other case (Windows paths): accepted
    r, log, got = _run(shell, tmp_path, lay, task_logon={"Foundry lanes client": "S4U",
                                                         "Foundry Studio client": "Interactive"},
                       task_args={"Foundry lanes client": "-m foundry_client run --headless"},
                       task_dir={"Foundry lanes client": str(lay["root"] / "app") + "\\",
                                 "Foundry Studio client": str(lay["root"] / "app").upper()})
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: done", r.stdout
    # a slot without a Studio account: its task is not asked for
    lay = _layout(tmp_path / "lanes-only", studio=False)
    r, log, got = _run(shell, tmp_path, lay, no_task="Foundry Studio client")
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "account-setup: done", r.stdout


@needs_bash
def test_slot_checkout_installs_the_tools_again_into_an_empty_rokit_home(slot, tmp_path):
    """Review fix 1c: an upgraded slot's new Rokit home starts empty (and a change of user
    empties it): a checkout that is not the first installs the game copy's tools again while the
    home has none; once it has some, it does not."""
    root, log = slot["root"], slot["log"]
    src = tmp_path / "src"
    _write(src / "rokit.toml", "[tools]\nrojo = \"rojo-rbx/rojo@7.4.4\"\n")
    subprocess.run(["git", "add", "-A"], cwd=src, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "2"],
                   cwd=src, check=True)
    subprocess.run(["git", "push", "-q", str(root / "Crash.git"), "HEAD:refs/heads/slot/T1"],
                   cwd=src, check=True)
    (root / "relay").mkdir()
    _write(root / "relay" / "mcp-relay.json", "{}")
    home = tmp_path / "rokit-home"
    (home / "bin").mkdir(parents=True)
    lg = _posix(tmp_path / "logs")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    # rokit install puts a tool's shim in the home's bin (self-install its own)
    _write(fakebin / "rokit", f'''#!/usr/bin/env bash
printf '%s|%s\\n' "$*" "${{ROKIT_ROOT:-}}" >> "{lg}/rokit.log"
case "$1" in
    install) tr -d '\\r' < rokit.toml | grep rojo >> "{lg}/toml.log"; : > "$ROKIT_ROOT/bin/rojo.exe" ;;
    self-install) : > "$ROKIT_ROOT/bin/rokit.exe" ;;
esac
''')
    fr = _write(tmp_path / "fake-reopen", "#!/usr/bin/env bash\necho reopened\n")
    e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
    e["PATH"] = str(fakebin) + os.pathsep + e.get("PATH", "")
    env = {**e, **slot["env"], "FOUNDRY_STUDIO_REOPEN": _posix(fr), "FOUNDRY_SLOT_NAP": "0",
           "FOUNDRY_MCP_RELAY_FILE": _posix(root / "relay" / "mcp-relay.json"),
           "FOUNDRY_ROKIT_ROOT": _posix(home)}

    def checkout():
        r = subprocess.run([BASH, str(WIN_DIR / "slot-checkout"), "slot/T1"], capture_output=True,
                           text=True, env=env, timeout=180)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout
    out = checkout()
    assert out.strip().endswith(" OK (first checkout)")
    assert [x.split("|")[0] for x in log("rokit.log")] == ["self-install", "install --no-trust-check"]
    # tools there: an ordinary checkout installs nothing
    out = checkout()
    assert out.strip().endswith(" OK (already there)") and not log("rokit.log")
    # the home emptied (an upgraded slot, a change of user): installed again, with this home
    for f in (home / "bin").iterdir():
        f.unlink()
    out = checkout()
    assert "the Rokit home " + _posix(home) + " has no tools yet" in out
    assert log("rokit.log") == ["install --no-trust-check|" + _posix(home)]
    # only rokit's own shim there (self-install's; first on PATH, so it is what runs): still no
    # tools
    for f in (home / "bin").iterdir():
        f.unlink()
    shutil.copyfile(fakebin / "rokit", home / "bin" / "rokit.exe")
    checkout()
    assert [x.split("|")[0] for x in log("rokit.log")] == ["install --no-trust-check"]
    assert log("toml.log") == ['rojo = "rojo-rbx/rojo@7.4.4"'] * 3
    # review fix 3 (round 2): a move to a commit whose rokit.toml changed, into an empty home:
    # the tools installed are the new commit's (read after its checkout), not the old HEAD's
    _write(src / "rokit.toml", "[tools]\nrojo = \"rojo-rbx/rojo@7.5.1\"\n")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-a",
                    "-m", "3"], cwd=src, check=True)
    subprocess.run(["git", "push", "-q", str(root / "Crash.git"), "HEAD:refs/heads/slot/T1"],
                   cwd=src, check=True)
    for f in (home / "bin").iterdir():
        f.unlink()
    out = checkout()
    assert out.strip().endswith(" OK") and "has no tools yet" in out, out
    assert log("toml.log") == ['rojo = "rojo-rbx/rojo@7.5.1"']
    assert [x.split("|")[0] for x in log("rokit.log")] == ["install --no-trust-check"]
    # a game copy with no rokit.toml: nothing to install
    for f in (home / "bin").iterdir():
        f.unlink()
    (root / "work" / "Crash" / "rokit.toml").unlink()
    checkout()
    assert not log("rokit.log")
