"""v0.181.354 (D62 part 2): the Windows slot installer's half (install/slot.ps1, slot-keys-win.py).

- A-M1: lanes, work, state, the Rokit home and the game mirrors inherit nothing (administrators,
  SYSTEM and the lanes account only; Users' read goes); an earlier lanes account's grants are
  removed with /T /L and a failure stops the run, so "no access any more" is true.
- B-07c: on state the lanes account adds files only, Modify on them by inheritance only.
- A-M2: slot.json keeps studio_user and its SID; a Studio account no longer named loses its
  relay grants (/remove:g /T /L), its client and its task.
- Gap 5: slot.json is read only after the early lock and the owner check, every value checked.
- A-L1: the slot lock (the gate's and foundry-slot reseed's) from the move to the restarts.
- A-L3: the certificate question on stderr. A-L6: the owner check before the link walk takes
  anything over. A-L7: one key form (slot-keys-win.py's). A-L9: the code's BSTR zeroed.

The installer never runs here (no accounts, ACLs, tasks or sshd on this PC): its functions and
blocks are cut from its text and run with -File under both PowerShells, with every call that
would change this PC (icacls, the task cmdlets, Get-Acl, the client stops) replaced by stand-ins
that record their calls; the slot lock runs for real on folders of the test, also against the
gate's own lock text (slots._mkdir_lock) under Git bash. The helper (api.py) runs as a script
with a stand-in TLS connection."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.stand_in import stand_in

from tests.release_key import unpinned
from tests.stand_in import stand_in
from tests.win_ps import SHELLS, needs_ps

ROOT = Path(__file__).resolve().parents[1]
# with no release key (v0.181.365 pins one: tests/test_release_key_r2b_v364.py)
PS1 = unpinned((ROOT / "install" / "slot.ps1").read_text(encoding="utf-8"))

LANES = "S-1-5-21-11-22-33-1002"
STUDIO = "S-1-5-21-11-22-33-1001"
OLD = "S-1-5-21-11-22-33-1003"
ME = "S-1-5-21-11-22-33-500"


def _fn(name: str) -> str:
    # a function of the installer: from its line to its own closing brace (column 0, never one
    # inside a here-string such as Enter-SlotLock's C#)
    i = PS1.index(f"\nfunction {name}(") if f"\nfunction {name}(" in PS1 else PS1.index(f"\nfunction {name} {{")
    first = PS1[i + 1:PS1.index("\n", i + 1)]
    if first.count("{") == first.count("}"):              # a function on one line
        return first + "\n"
    out, here = [], False
    for ln in PS1[i + 1:].split("\n"):
        out.append(ln)
        if here:
            here = not ln.startswith(("'@", '"@'))
        elif ln.rstrip().endswith(("@'", '@"')):
            here = True
        elif ln == "}":
            return "\n".join(out) + "\n"
    raise AssertionError(name)


def _block(start: str, end: str) -> str:
    a = PS1.index(start)
    return PS1[a:PS1.index(end, a)] + "\n"


HEAD = ("$ErrorActionPreference = 'Stop'\n"
        "$Utf8 = New-Object System.Text.UTF8Encoding($false)\n"
        'function Die([string]$t) { [Console]::Out.WriteLine("DIE: $t"); exit 1 }\n'
        'function Warn([string]$t) { [Console]::Out.WriteLine("WARN: $t") }\n'
        'function Ok([string]$t) { [Console]::Out.WriteLine("OK: $t") }\n'
        'function Say([string]$t) { [Console]::Out.WriteLine("SAY: $t") }\n'
        'function Rec([string]$t) { [Console]::Out.WriteLine("STUB $t") }\n')

# icacls as a stand-in: each call is recorded; ICACLS_RC fails the calls whose text holds
# ICACLS_FAIL (all when it is empty)
ICACLS = r"""
function icacls {
    $line = ($args | ForEach-Object { [string]$_ }) -join ' '
    Rec "icacls $line"
    $global:LASTEXITCODE = 0
    if ($env:ICACLS_RC -and (-not $env:ICACLS_FAIL -or $line.Contains($env:ICACLS_FAIL))) { $global:LASTEXITCODE = [int]$env:ICACLS_RC }
}
"""

# Get-Acl as a stand-in: the folder's own entries from FAKE_RULES ("Allow:SID,Deny:SID,...")
GETACL = r"""
function Get-Acl {
    param([string]$LiteralPath)
    $o = [pscustomobject]@{}
    $o | Add-Member -MemberType ScriptMethod -Name GetAccessRules -Value {
        param($a, $b, $c)
        @($env:FAKE_RULES.Split(',') | Where-Object { $_ } | ForEach-Object {
            $p = $_.Split(':')
            [pscustomobject]@{ AccessControlType = $p[0]; IdentityReference = [pscustomobject]@{ Value = $p[1] } }
        })
    }
    return $o
}
"""


def _run_ps(shell: str, tmp_path: Path, text: str, env: dict | None = None, name: str = "t.ps1",
            timeout: int = 180) -> subprocess.CompletedProcess:
    f = tmp_path / name
    f.write_text(text, encoding="utf-8")
    return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(f)],
                          capture_output=True, text=True, timeout=timeout, cwd=str(tmp_path),
                          env={**os.environ, **(env or {})})


def _stubs(out: str) -> list:
    return [ln[5:] for ln in out.splitlines() if ln.startswith("STUB ")]


def _junction(link: Path, target: Path) -> bool:
    target.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
    return r.returncode == 0 and link.exists()


# ------------------------------------------------------------------------------- A-L7

def _skw():
    spec = importlib.util.spec_from_file_location("slot_keys_win_v354", ROOT / "install" / "slot-keys-win.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_installer_and_the_key_sync_share_one_key_form():
    mod = _skw()
    m = re.search(r"^\$PubKeyPattern = '([^']*)'$", PS1, re.M)
    assert m, "no $PubKeyPattern line"
    assert m.group(1) == mod.PUBKEY_PATTERN
    assert mod.PUBKEY_RE.pattern == mod.PUBKEY_PATTERN
    # the call site uses it (no prefix test left), case-sensitive on the trimmed text
    assert "$keys = @(Select-PubKeys $keysJson)" in PS1
    assert '"^(ssh-|ecdsa-|sk-)"' not in PS1
    f = _fn("Select-PubKeys")
    assert "[regex]::IsMatch($t, $PubKeyPattern)" in f and "$t = $k.Trim()" in f
    assert "-match $PubKeyPattern" not in f


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_installer_keeps_exactly_the_keys_the_key_sync_keeps(tmp_path, shell):
    mod = _skw()
    b64 = "AAAAC3NzaC1lZDI1NTE5AAAAIOm3" + "A" * 40
    keys = [f"ssh-ed25519 {b64} victor@pc", f"ssh-rsa {b64}", f"ssh-ed25519 {b64}\n",
            f"  ecdsa-sha2-nistp256 {b64} x  ", f"sk-ssh-ed25519@openssh.com {b64} key",
            f"ssh-ed25519 {b64}\nssh-rsa {b64} planted",            # a line break inside: dropped
            f"ssh-ed25519 {b64} " + "c" * 201,                      # comment too long
            f"SSH-ED25519 {b64}", "ssh-foo bar", f"ssh-ed25519 short", "ecdsa-sha2-nistp999 " + b64,
            {"key": f"ssh-rsa {b64}"}, 5, None]
    want = [k.strip() for k in keys if isinstance(k, str) and mod.PUBKEY_RE.match(k.strip())]
    assert len(want) == 5
    pattern = re.search(r"^\$PubKeyPattern = '[^']*'$", PS1, re.M).group(0)
    text = (HEAD + pattern + "\n" + _fn("Select-PubKeys") +
            "foreach ($x in @(Select-PubKeys $env:KEYS_JSON)) { "
            "[Console]::Out.WriteLine('KEY ' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($x))) }\n"
            "[Console]::Out.WriteLine('N ' + @(Select-PubKeys '[]').Count + ' ' + @(Select-PubKeys '').Count)\n")
    r = _run_ps(shell, tmp_path, text, {"KEYS_JSON": json.dumps(keys)})
    import base64
    got = [base64.b64decode(ln[4:]).decode("utf-8") for ln in r.stdout.splitlines() if ln.startswith("KEY ")]
    assert got == want, r.stdout + r.stderr
    assert "N 0 0" in r.stdout


# ------------------------------------------------------------------------------- A-L3

WS_PS1 = (ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8")


def _helper(tmp_path, script=None) -> Path:
    m = re.search(r"\$Helper = @'\n(.*?)\n'@\n", script or PS1, re.S)
    f = tmp_path / "api.py"
    f.write_text(m.group(1), encoding="utf-8")
    return f


@pytest.mark.parametrize("kind", ["slot", "workstation"])
@pytest.mark.parametrize("answer,ok", [("y\n", True), ("n\n", False)])
def test_the_certificate_question_is_on_the_console_not_on_captured_stdout(tmp_path, answer, ok, kind):
    """The installer captures the helper's stdout (Invoke-Helper): the fingerprint and the
    question go to stderr, which reaches the console, and the answer is read after them.
    v0.181.365: workstation.ps1 does it too."""
    script = {"slot": PS1, "workstation": WS_PS1}[kind]
    api = _helper(tmp_path, script)
    run = tmp_path / "run.py"
    run.write_text(
        f"import http.client, json, runpy, ssl, sys\nKIND = {kind!r}\n"
        "class Sock:\n"
        "    def getpeercert(self, binary_form=False): return b'cert-bytes'\n"
        "class Resp:\n"
        "    status = 200\n"
        "    def read(self): return json.dumps({'kind': KIND, 'machine': 'm1', 'project': 'p', 'slot': 's1',\n"
        "                                       'router_version': '0.181.354', 'key': 'K' * 30}).encode()\n"
        "class Conn:\n"
        "    def __init__(self, *a, **k): self.sock, self.ctx = Sock(), k['context']\n"
        "    def close(self): pass\n"
        "    def connect(self):\n"                    # a self-signed certificate (v0.181.379)
        "        if self.ctx.check_hostname:\n"
        "            e = ssl.SSLCertVerificationError(1, 'x'); e.verify_message = 'self-signed'; raise e\n"
        "    def request(self, *a, **k): pass\n"
        "    def getresponse(self): return Resp()\n"
        "http.client.HTTPSConnection = Conn\n"
        f"sys.argv = [{str(api)!r}, 'enroll']\n"
        f"runpy.run_path({str(api)!r}, run_name='__main__')\n", encoding="utf-8")
    env = {**os.environ, "ROUTER": "https://127.0.0.1:9", "FINGERPRINT": "", "CODE": "FNDR-AAAA-BBBB-CCCC",
           "OUT": str(tmp_path / "enroll.json"), "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, "-I", str(run)], input=answer, capture_output=True, text=True,
                       timeout=60, env=env)
    fp = hashlib.sha256(b"cert-bytes").hexdigest().upper()
    fp = ":".join(fp[i:i + 2] for i in range(0, len(fp), 2))
    assert f"router certificate SHA-256: {fp}" in r.stderr and "[y/N]" in r.stderr, r.stderr
    assert "certificate" not in r.stdout and fp not in r.stdout and "[y/N]" not in r.stdout
    if ok:
        said = {"slot": "OK  enrolled as m1", "workstation": "OK  enrolled: m1 for p"}[kind]
        assert r.returncode == 0 and said in r.stdout, r.stdout + r.stderr
        assert json.loads((tmp_path / "enroll.json").read_text(encoding="utf-8"))["tls_pinned"] == fp
    else:
        assert r.returncode != 0 and "certificate not confirmed" in r.stderr
        assert not (tmp_path / "enroll.json").exists()
    helper = re.search(r"\$Helper = @'\n(.*?)\n'@\n", script, re.S).group(1)
    assert "input(" not in helper and 'print(f"   router certificate' not in helper


# ------------------------------------------------------------------------------- gap 5

def _sj_script() -> str:
    return (HEAD + _fn("Format-Shown") + _fn("Read-SlotJson") +
            "function Die([string]$t) { throw \"DIE: $t\" }\n"
            "foreach ($f in $env:SJ_FILES.Split('|')) {\n"
            "    try {\n"
            "        $k = Read-SlotJson $f\n"
            "        $vals = foreach ($n in 'router','fingerprint','lanes_user','lanes_user_prev','studio_user','studio_sid','studio_user_prev','studio_sid_prev') { \"$n=$($k[$n])\" }\n"
            "        [Console]::Out.WriteLine(\"CASE $(Split-Path -Leaf (Split-Path -Parent $f)) \" + ($vals -join ';'))\n"
            "    } catch { [Console]::Out.WriteLine(\"CASE $(Split-Path -Leaf (Split-Path -Parent $f)) \" + $_.Exception.Message) }\n"
            "}\n")


FP = ":".join(["AB"] * 32)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_json_values_are_checked_before_any_use(tmp_path, shell):
    good = {"router": "http://192.168.0.10:11435/", "fingerprint": FP, "lanes_user": "slotlanes",
            "studio_user": "slotstudio", "studio_sid": STUDIO, "slot": "../../x", "project": "a b"}
    cases = {
        "missing": None,
        "good": good,
        "v6": {"router": "https://[fe80::1]:11436"},
        "badrouter": {**good, "router": "http://x/../evil"},
        "fileurl": {**good, "router": "file://c:/x"},
        "userinfo": {**good, "router": "http://user@host:1"},
        "badfp": {**good, "fingerprint": "AB:CD"},
        "badlanes": {**good, "lanes_user": "a;b"},
        "numlanes": {**good, "lanes_user": 5},
        "badprev": {**good, "studio_user_prev": "x\u0007y"},
        "badsid": {**good, "studio_sid": "S-1-5-18"},
        "array": [good],
        "bom": "\ufeff" + json.dumps(good),
        "notjson": "{router:",
        "empty": "",
        "folder": "DIR",
    }
    files = []
    for name, body in cases.items():
        d = tmp_path / name
        d.mkdir()
        f = d / "slot.json"
        if body == "DIR":
            f.mkdir()
        elif isinstance(body, str):
            f.write_text(body, encoding="utf-8")
        elif body is not None:
            f.write_text(json.dumps(body), encoding="utf-8")
        files.append(str(f))
    r = _run_ps(shell, tmp_path, _sj_script(), {"SJ_FILES": "|".join(files)})
    got = {ln.split(" ", 2)[1]: ln.split(" ", 2)[2] for ln in r.stdout.splitlines() if ln.startswith("CASE ")}
    assert len(got) == len(cases), r.stdout + r.stderr
    assert got["bom"] == got["good"]
    assert got["missing"] == "router=;fingerprint=;lanes_user=;lanes_user_prev=;studio_user=;studio_sid=;studio_user_prev=;studio_sid_prev="
    assert got["good"] == (f"router=http://192.168.0.10:11435/;fingerprint={FP};lanes_user=slotlanes;lanes_user_prev=;"
                           f"studio_user=slotstudio;studio_sid={STUDIO};studio_user_prev=;studio_sid_prev=")
    assert got["v6"].startswith("router=https://[fe80::1]:11436;")
    for name, key in (("badrouter", "router"), ("fileurl", "router"), ("userinfo", "router"), ("badfp", "fingerprint"),
                      ("badlanes", "lanes_user"), ("numlanes", "lanes_user"), ("badprev", "studio_user_prev"),
                      ("badsid", "studio_sid")):
        assert got[name].startswith("DIE: ") and f"its {key} is not of the expected form" in got[name], (name, got[name])
        assert "fix or remove it" in got[name]
    assert "('x?y')" in got["badprev"] and "('5')" in got["numlanes"]
    for name in ("array", "notjson", "empty"):
        assert got[name].startswith("DIE: ") and "cannot be read (not a JSON object)" in got[name], (name, got[name])
    assert got["folder"].startswith("DIE: ") and "is a link or a folder" in got["folder"]


def test_slot_json_is_read_only_after_the_early_lock_and_the_owner_check():
    try_at = PS1.index("\ntry {")
    pre = PS1[PS1.index('$slotJson = Join-Path $slotDir "slot.json"'):try_at]
    # before the lock: only whether it is there (no read, no value taken)
    assert "$slotJsonFound = Test-Path -LiteralPath $slotJson" in pre
    for s in ("Get-Content", "ConvertFrom-Json", "$known", "Read-SlotJson"):
        assert s not in pre, s
    assert PS1.count("Read-SlotJson $slotJson") == 1
    read = PS1.index("$known = Read-SlotJson $slotJson")
    early = PS1.index("# ------------------------------------------------------------------- C:\\Foundry, locked first")
    owner = PS1.index("$foreign = @(Get-ForeignOwned $Root $trusted $alsoIn)")
    setowner = PS1.index('& icacls $Root /setowner "*S-1-5-32-544" /T /L /C /Q')
    locked = PS1.index('Ok "$Root locked (administrators and SYSTEM write, other accounts read)"')
    health = PS1.index('$rv = [string](Invoke-Helper @("health"))')
    assert try_at < early < owner < setowner < locked < read < health < PS1.index('Say "2/8 enrollment"')
    # nothing of slot.json is used before it is read
    for use in ("$known.router", "$known.fingerprint", "$known.lanes_user", "Get-StudioChange $known $studio"):
        assert read < PS1.index(use), use
    assert "$known.lanes_user_prev" in PS1[read:health]
    # the owner check trusts only this account and the accounts named on the command line
    blk = PS1[early:locked]
    assert '"S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464", $meSid)' in blk
    assert "$lanesAcct.Me" not in blk
    assert "PtrToStringAuto" not in PS1


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_slot_json_step_takes_checked_values_and_names_a_changed_studio_account(tmp_path, shell):
    blk = _block("    # ------------------------------------------------------------------------ slot.json (gap 5)",
                 "    # this installer must match the router's release")
    stubs = (r"""
$accts = @{ slotlanes = 'S-1-5-21-11-22-33-1002'; newstudio = 'S-1-5-21-11-22-33-1009'; olds = 'S-1-5-21-11-22-33-1001' }
function Get-StudioAccount([string]$Name, [string]$Opt = "-StudioUser") {
    Rec "check $Opt $Name"
    @{ Name = $Name; Sid = $accts[$Name]; Me = 'S-1-5-21-11-22-33-500'; MeName = 'PC1\Admin' }
}
function Get-RouterFromClient { Rec "asked"; return $env:FROM_CLIENT }
$env:COMPUTERNAME = 'PC1'
$slotJson = $env:SJ
$keyFile = Join-Path $env:TEMP 'no-such-key-354.txt'
$Repair = $false
$Router = $env:OPT_ROUTER
$Fingerprint = $env:OPT_FP
$LanesUser = $env:OPT_LANES
$lanesAcct = $null
if ($LanesUser) { $lanesAcct = Get-StudioAccount $LanesUser '-LanesUser' }
$studio = $null
if ($env:OPT_STUDIO) { $studio = @{ Name = $env:OPT_STUDIO; Sid = $accts[$env:OPT_STUDIO] } }
$prevLanes = ''; $oldLanesSid = ''; $prevStudio = ''; $oldStudioSid = ''
""")
    tail = ('[Console]::Out.WriteLine("R router=$Router fp=$Fingerprint lanes=$LanesUser lanesSid=$($lanesAcct.Sid) '
            'prevLanes=$prevLanes prevStudio=$prevStudio oldStudio=$oldStudioSid")\n')
    text = HEAD + _fn("Format-Shown") + _fn("Read-SlotJson") + _fn("Get-StudioChange") + _fn("Update-RootCertificates") + \
        _fn("Add-Scheme") + stubs + blk + tail

    def run(sj: dict | None, **opt):
        f = tmp_path / "slot.json"
        if f.exists():
            f.unlink()
        if sj is not None:
            f.write_text(json.dumps(sj), encoding="utf-8")
        env = {"SJ": str(f), "OPT_ROUTER": opt.get("router", ""), "OPT_LANES": opt.get("lanes", ""),
               "OPT_STUDIO": opt.get("studio", ""), "FROM_CLIENT": opt.get("client", ""),
               "OPT_FP": opt.get("fp", "")}
        r = _run_ps(shell, tmp_path, text, env)
        lines = r.stdout.strip().splitlines()
        return (lines[-1] if lines else "") + "", r

    sj = {"router": "http://10.0.0.1:11435/", "fingerprint": FP, "lanes_user": "slotlanes",
          "studio_user": "olds", "studio_sid": STUDIO}
    last, r = run(sj, studio="newstudio")
    assert last == (f"R router=http://10.0.0.1:11435 fp={FP} lanes=slotlanes lanesSid={LANES} prevLanes= "
                    f"prevStudio=olds oldStudio={STUDIO}"), r.stdout + r.stderr
    assert "STUB check -LanesUser slotlanes" in r.stdout and "STUB asked" not in r.stdout
    # an option of this run wins; the same Studio account named again: nothing to take away
    last, r = run(sj, router="https://10.0.0.2:11436", studio="olds")
    assert last.startswith("R router=https://10.0.0.2:11436 ") and last.endswith("prevStudio= oldStudio="), r.stdout
    # v0.181.379: -Fingerprint none forgets the stored one
    last, r = run(sj, studio="olds", fp="none")
    assert last.startswith("R router=http://10.0.0.1:11435 fp= lanes="), r.stdout + r.stderr
    # no -StudioUser: the recorded one goes
    last, r = run(sj)
    assert last.endswith(f"prevStudio=olds oldStudio={STUDIO}"), r.stdout
    # a changed lanes account is named from slot.json too
    last, r = run({**sj, "lanes_user": "oldlanes"}, lanes="slotlanes", studio="olds")
    assert "prevLanes=oldlanes" in last, r.stdout
    # a bad value stops the run before any use (even when an option names that value)
    last, r = run({**sj, "router": "http://evil/../x"}, router="http://10.0.0.3:1")
    assert r.returncode == 1 and last.startswith("DIE: ") and "its router is not of the expected form" in last
    assert "STUB check" not in r.stdout
    # no slot.json and no router: this account's client.toml (or the question)
    last, r = run(None, lanes="slotlanes", client="10.0.0.4:11435")
    assert "STUB asked" in r.stdout and last.startswith("R router=http://10.0.0.4:11435 "), r.stdout
    # the old Studio account cannot become the lanes account in the same run
    last, r = run({**sj, "lanes_user": "slotlanes"}, lanes="olds", studio="newstudio")
    assert r.returncode == 1 and "-LanesUser: 'olds' was this slot's Studio account until now" in last, r.stdout
    # no lanes account anywhere
    last, r = run({"router": "http://10.0.0.1:1"})
    assert r.returncode == 1 and last.startswith("DIE: -LanesUser <account>"), r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_which_studio_account_is_taken_away(tmp_path, shell):
    cases = [
        ("none", "@{}", "$null", "|"),
        ("same", f"@{{ studio_user = 'a'; studio_sid = '{STUDIO}' }}", f"@{{ Name = 'a'; Sid = '{STUDIO}' }}", "|"),
        ("other", f"@{{ studio_user = 'a'; studio_sid = '{STUDIO}' }}", f"@{{ Name = 'b'; Sid = '{LANES}' }}",
         f"a|{STUDIO}"),
        ("nostudio", f"@{{ studio_user = 'a'; studio_sid = '{STUDIO}' }}", "$null", f"a|{STUDIO}"),
        ("remade", f"@{{ studio_user = 'a'; studio_sid = '{STUDIO}' }}", f"@{{ Name = 'a'; Sid = '{OLD}' }}",
         f"a|{STUDIO}"),
        ("pending", f"@{{ studio_user = 'b'; studio_sid = '{LANES}'; studio_user_prev = 'c'; studio_sid_prev = '{OLD}' }}",
         f"@{{ Name = 'b'; Sid = '{LANES}' }}", f"c|{OLD}"),
        ("back", f"@{{ studio_user = 'b'; studio_sid = '{LANES}'; studio_user_prev = 'c'; studio_sid_prev = '{OLD}' }}",
         f"@{{ Name = 'c'; Sid = '{OLD}' }}", "|"),
        ("gone", "@{ studio_user = 'zz-nobody-354' }", "$null", "zz-nobody-354|"),
        ("case", "@{ studio_user = 'slotstudio' }", "@{ Name = 'SlotStudio'; Sid = 'S-1-5-21-1-2-3-4' }", "|"),
    ]
    body = "".join(f"$c = Get-StudioChange ({k}) ({s}); [Console]::Out.WriteLine('C {n} ' + $c.Name + '|' + $c.Sid)\n"
                   for n, k, s, _ in cases)
    r = _run_ps(shell, tmp_path, HEAD + _fn("Get-StudioChange") + body)
    got = dict(ln[2:].split(" ", 1) if " " in ln[2:] else (ln[2:], "") for ln in r.stdout.splitlines() if ln.startswith("C "))
    for n, _, _, want in cases:
        assert got.get(n) == want, (n, r.stdout + r.stderr)


# ------------------------------------------------------------------------------- A-L9

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_enrolment_code_is_read_and_its_bstr_zeroed(tmp_path, shell):
    f = _fn("Read-SecretCode")
    assert f.index("try {") < f.index("SecureStringToBSTR($s)") < f.index("} finally {") < \
        f.index("[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)")
    assert "PtrToStringBSTR($bstr)" in f and "$s.Dispose()" in f
    # both prompts go through it; no other copy of a code is made
    assert PS1.count("SecureStringToBSTR") == 1
    assert '$code = Read-SecretCode "Enrollment code to re-enrol, or Enter to repair / upgrade this slot"' in PS1
    assert '$code = Read-SecretCode "One-time code from Access -> Machines (FNDR-XXXX-XXXX-XXXX)"' in PS1
    stub = ("function Read-Host { param([string]$Prompt, [switch]$AsSecureString)\n"
            "    Rec \"read $Prompt secure=$AsSecureString\"\n"
            "    $s = New-Object Security.SecureString; foreach ($c in 'FNDR-AAAA-BBBB-CCCC'.ToCharArray()) { $s.AppendChar($c) }; $s }\n")
    r = _run_ps(shell, tmp_path, HEAD + f + stub + "[Console]::Out.WriteLine('CODE ' + (Read-SecretCode 'One-time code'))\n")
    assert "STUB read One-time code secure=True" in r.stdout and "CODE FNDR-AAAA-BBBB-CCCC" in r.stdout, r.stdout + r.stderr


# ------------------------------------------------------------------------------- A-L1

def _lock_text(body: str) -> str:
    return (HEAD + _fn("Start-SlotLockBeat") + _fn("Enter-SlotLock") + _fn("Exit-SlotLock") +
            "$slotDir = $env:SLOTDIR\n$script:SlotLock = $null\n" + body)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_slot_lock_is_taken_and_let_go(tmp_path, shell):
    slot = tmp_path / "studio-slot"
    slot.mkdir()
    lock = slot / ".slot.lock.d"
    body = ("$ok = Enter-SlotLock 2 60\n"
            "[Console]::Out.WriteLine('HELD ' + $ok + ' ' + [IO.File]::ReadAllText((Join-Path $slotDir '.slot.lock.d\\owner')))\n"
            "Exit-SlotLock\n"
            "[Console]::Out.WriteLine('GONE ' + -not (Test-Path (Join-Path $slotDir '.slot.lock.d')))\n"
            "Exit-SlotLock\n"                                     # a second call: nothing
            "[Console]::Out.WriteLine('AGAIN')\n")
    r = _run_ps(shell, tmp_path, _lock_text(body), {"SLOTDIR": str(slot)})
    assert re.search(r"^HELD True slot\.ps1\.\d+\.[0-9a-f]{12}$", r.stdout, re.M), r.stdout + r.stderr
    assert "GONE True" in r.stdout and "AGAIN" in r.stdout and not lock.exists()
    # a lock another holder keeps (fresh): waited for, never taken, left as it is
    lock.mkdir()
    (lock / "owner").write_text("12.34.56", encoding="utf-8")
    t0 = time.monotonic()
    r = _run_ps(shell, tmp_path, _lock_text("[Console]::Out.WriteLine('HELD ' + (Enter-SlotLock 2 60))\n"),
                {"SLOTDIR": str(slot)})
    assert "HELD False" in r.stdout and time.monotonic() - t0 >= 2, r.stdout + r.stderr
    assert (lock / "owner").read_text(encoding="utf-8") == "12.34.56"
    # one left by a holder that died (untouched for over 15 minutes): taken over
    old = time.time() - 1200
    os.utime(lock, (old, old))
    r = _run_ps(shell, tmp_path, _lock_text("$ok = Enter-SlotLock 5 60\n"
                                            "[Console]::Out.WriteLine('HELD ' + $ok + ' ' + [IO.File]::ReadAllText((Join-Path $slotDir '.slot.lock.d\\owner')))\n"
                                            "Exit-SlotLock\n"), {"SLOTDIR": str(slot)})
    assert re.search(r"^HELD True slot\.ps1\.", r.stdout, re.M), r.stdout + r.stderr
    assert not lock.exists() and not list(slot.glob(".slot.lock.d.stale.*"))


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_slot_lock_is_touched_while_held_and_let_go_by_a_stop(tmp_path, shell):
    slot = tmp_path / "studio-slot"
    slot.mkdir()
    body = ("try {\n"
            "    $null = Enter-SlotLock 2 1\n"
            "    $d = Join-Path $slotDir '.slot.lock.d'\n"
            "    [IO.Directory]::SetLastWriteTimeUtc($d, [DateTime]::UtcNow.AddHours(-1))\n"
            "    Start-Sleep -Seconds 4\n"
            "    $age = ([DateTime]::UtcNow - [IO.Directory]::GetLastWriteTimeUtc($d)).TotalSeconds\n"
            "    [Console]::Out.WriteLine('AGE ' + [int]$age)\n"
            "    Die 'stopped on the way'\n"
            "} finally { Exit-SlotLock }\n")
    r = _run_ps(shell, tmp_path, _lock_text(body), {"SLOTDIR": str(slot)})
    m = re.search(r"^AGE (\d+)$", r.stdout, re.M)
    assert m and int(m.group(1)) < 10, r.stdout + r.stderr
    assert "DIE: stopped on the way" in r.stdout and r.returncode == 1
    assert not (slot / ".slot.lock.d").exists()


def _gnu_bash():
    for b in [r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe", shutil.which("bash") or ""]:
        if b and os.path.exists(b):
            try:
                v = subprocess.run([b, "--version"], capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                continue
            if "GNU bash" in v.stdout:
                return b
    return ""


@needs_ps
@pytest.mark.skipif(not _gnu_bash(), reason="no GNU bash")
def test_the_gate_waits_for_the_installers_slot_lock(tmp_path):
    """The gate's own lock text (slots._mkdir_lock, run by Git bash as on the slot) finds the
    installer's lock held, and takes it once the installer let it go."""
    from foundry_coordinator import slots
    assert slots.LOCK_FILE + ".d" == ".slot.lock.d" and slots.LOCK_STALE_S == 900
    f = _fn("Enter-SlotLock")
    assert '$dir = Join-Path $slotDir ".slot.lock.d"' in f and "-gt 900" in f
    slot = tmp_path / "studio-slot"
    slot.mkdir()
    root = str(slot).replace("\\", "/")
    gate = slots._mkdir_lock(root, 2, "echo BUSY; exit 3") + "echo GOT"
    bash = _gnu_bash()
    shell = SHELLS[0]
    script = tmp_path / "hold.ps1"
    script.write_text(_lock_text("try { $null = Enter-SlotLock 2 60; [Console]::Out.WriteLine('HELD'); "
                                 "[Console]::Out.Flush(); Start-Sleep -Seconds 8 } finally { Exit-SlotLock }\n"),
                      encoding="utf-8")
    p = subprocess.Popen([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(tmp_path),
                         env={**os.environ, "SLOTDIR": str(slot)})
    try:
        assert p.stdout.readline().strip() == "HELD"
        r = subprocess.run([bash, "-c", gate], capture_output=True, text=True, timeout=60)
        assert r.returncode == 3 and "BUSY" in r.stdout, r.stdout + r.stderr
        p.wait(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
    assert not (slot / ".slot.lock.d").exists()
    r = subprocess.run([bash, "-c", gate], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "GOT" in r.stdout, r.stdout + r.stderr
    assert not (slot / ".slot.lock.d").exists()          # the gate's shell let it go at its exit


def test_the_slot_lock_spans_the_move_and_the_restarts():
    step4 = PS1.index('Say "4/8 Foundry v$version"')
    enter = PS1.index("if (-not (Enter-SlotLock)) {")
    move = PS1.index("if ($running -and (Get-ExactTag $app) -ne \"v$version\") {")
    idle = PS1.index("& $bash -lc \"'$fs' idle\" | Out-Null", move)
    restart = PS1.index('Start-ScheduledTask -TaskName "Foundry lanes client"', idle)
    studio_task = PS1.index('Register-ScheduledTask -TaskName "Foundry Studio client"', restart)
    exit_ = PS1.index("    Exit-SlotLock\n", studio_task)
    keys = PS1.index('Register-ScheduledTask -TaskName "Foundry slot keys"')
    assert step4 < enter < move < idle < restart < studio_task < exit_ < keys
    fin = PS1[PS1.index("} finally {\n    Remove-Item -Recurse -Force $work"):]
    assert fin.index("Exit-SlotLock") < fin.index("\n}\n")
    assert PS1.count("Enter-SlotLock") == 2 and PS1.count("Exit-SlotLock") >= 3     # call, definition, two lets
    stop = re.search(r'Die "the slot is busy: its slot lock[^\n]*', PS1).group(0)
    assert "was held for 5 minutes" in stop


# ------------------------------------------------------------------------------- A-M1, B-07c

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_lanes_folder_inherits_nothing_and_keeps_only_its_accounts(tmp_path, shell):
    d = tmp_path / "lanes"
    d.mkdir()
    text = (HEAD + ICACLS + GETACL + "function Test-Exit([string]$What, [switch]$Soft) { if ($LASTEXITCODE -ne 0) { Die \"$What failed (exit $LASTEXITCODE)\" } }\n" +
            "function Assert-NoReparse([string]$Path, [string]$Who = 'the lanes account') { Rec \"walk $Path ($Who)\" }\n" +
            _fn("Grant-AccountFolder") + _fn("Close-AccountFolder") +
            f"Close-AccountFolder $env:D @('{LANES}')\n"
            f"Grant-AccountFolder $env:D '{LANES}' -FilesOnly\n"
            f"Grant-AccountFolder $env:D '{LANES}'\n")
    rules = f"Allow:S-1-5-32-544,Allow:S-1-5-18,Allow:{LANES},Allow:{ME},Allow:{OLD},Deny:{STUDIO},Allow:S-1-5-32-545"
    r = _run_ps(shell, tmp_path, text, {"D": str(d), "FAKE_RULES": rules})
    calls = _stubs(r.stdout)
    p = str(d)
    assert calls == [
        f"walk {p} (the lanes account)",
        f"icacls {p} /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F /L",
        f"icacls {p} /remove:g *{ME} /L /C /Q",
        f"icacls {p} /remove:g *{OLD} /L /C /Q",
        f"icacls {p} /remove:g *S-1-5-32-545 /L /C /Q",
        # state: files only (no add-folder on it, Modify on the files by inheritance only)
        f"walk {p} (the lanes account)",
        f"icacls {p} /grant:r *{LANES}:(RD,X,RA,REA,RC,S,WD) /L",
        f"icacls {p} /grant *{LANES}:(OI)(IO)M /L",
        # lanes, work, the Rokit home: as before
        f"walk {p} (the lanes account)",
        f"icacls {p} /grant:r *{LANES}:(RD,X,RA,REA,RC,S,WD,AD) /L",
        f"icacls {p} /grant *{LANES}:(OI)(CI)(IO)M /L",
    ], r.stdout + r.stderr
    # a failed icacls stops the run
    r = _run_ps(shell, tmp_path, text, {"D": str(d), "FAKE_RULES": rules, "ICACLS_RC": "5", "ICACLS_FAIL": "/inheritance:r"})
    assert r.returncode == 1 and "DIE: icacls" in r.stdout and "/remove:g" not in r.stdout


def _step5_text() -> str:
    return _block("    foreach ($d in $lanes, $workDir, $stateDir, $rokitHome) {",
                  "    # v0.181.351 (item 2): the lanes account no longer reads the slot key")


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_step_5_closes_the_lanes_folders_and_the_game_mirrors(tmp_path, shell):
    slot = tmp_path / "studio-slot"
    for n in ("work", "state", "rokit", "AnimalUprising.git", "Other.git", "foundry.git", "notamirror"):
        (slot / n).mkdir(parents=True)
    (tmp_path / "lanes").mkdir()
    pre = (HEAD + ICACLS + GETACL +
           "function Test-Exit([string]$What, [switch]$Soft) { if ($LASTEXITCODE -ne 0) { Die \"$What failed (exit $LASTEXITCODE)\" } }\n"
           "function Set-KeepFile([string]$Dir) { Rec \"keep $(Split-Path -Leaf $Dir)\" }\n"
           "function Close-AccountFolder([string]$Path, [string[]]$Keep) { Rec \"close $(Split-Path -Leaf $Path) keep=$($Keep -join ',')\" }\n"
           "function Grant-AccountFolder([string]$Path, [string]$Sid, [string]$Who = 'the lanes account', [switch]$FilesOnly) { Rec \"grant $(Split-Path -Leaf $Path) $Sid files=$FilesOnly\" }\n"
           f"$lanesAcct = @{{ Sid = '{LANES}'; Me = '{ME}' }}\n"
           "$slotDir = $env:SLOT\n$lanes = $env:LANES_DIR\n"
           "$workDir = Join-Path $slotDir 'work'\n$stateDir = Join-Path $slotDir 'state'\n$rokitHome = Join-Path $slotDir 'rokit'\n")
    rules = f"Allow:S-1-5-32-544,Allow:S-1-5-18,Allow:{LANES},Allow:S-1-5-32-545,Deny:{STUDIO}"
    env = {"SLOT": str(slot), "LANES_DIR": str(tmp_path / "lanes"), "FAKE_RULES": rules}
    r = _run_ps(shell, tmp_path, pre + _step5_text() + "[Console]::Out.WriteLine('DONE')\n", env)
    assert "DONE" in r.stdout, r.stdout + r.stderr
    calls = _stubs(r.stdout)
    folders = calls[:12]
    assert folders == [x for n, files in (("lanes", False), ("work", False), ("state", True), ("rokit", False))
                       for x in (f"close {n} keep={LANES}", f"keep {n}", f"grant {n} {LANES} files={files}")]
    mirrors = calls[12:]
    for m in ("AnimalUprising.git", "Other.git"):
        p = str(slot / m)
        assert f"icacls {p} /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F *{LANES}:(OI)(CI)RX /L" in mirrors
        assert f"icacls {p} /remove:g *S-1-5-32-545 /L /C /Q" in mirrors
    assert len(mirrors) == 4 and not any("foundry.git" in c or "notamirror" in c for c in mirrors), mirrors
    # a mirror that is a link: stopped before any icacls on it
    if not _junction(slot / "Evil.git", tmp_path / "elsewhere"):
        pytest.skip("no junction could be made here")
    r = _run_ps(shell, tmp_path, pre + _step5_text(), env)
    assert r.returncode == 1 and f"DIE: {slot / 'Evil.git'} is a link" in r.stdout, r.stdout + r.stderr
    assert "Evil.git /inheritance" not in r.stdout


def test_step_5_text_keeps_the_rules():
    blk = _step5_text()
    assert blk.index("Close-AccountFolder $d @($lanesAcct.Sid)") < blk.index("Set-KeepFile $d") < \
        blk.index("Grant-AccountFolder $d $lanesAcct.Sid")
    assert "if ($d -eq $stateDir) { Grant-AccountFolder $d $lanesAcct.Sid -FilesOnly } else { Grant-AccountFolder $d $lanesAcct.Sid }" in blk
    # Close-AccountFolder: the link walk before its first icacls, nothing inherited, /L
    c = _fn("Close-AccountFolder")
    assert c.index("Assert-NoReparse $Path $Who") < c.index("& icacls")
    assert '& icacls $Path /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /L | Out-Null' in c
    assert "S-1-5-32-545" not in c
    # the Studio account's deny entries may stay (harmless)
    assert '& icacls $d /deny "*$($studio.Sid):(OI)(CI)RX" /L /C /Q | Out-Null' in PS1
    # the old "this account's lanes grant" removal is Close-AccountFolder's now
    assert '/remove:g "*$($lanesAcct.Me)"' not in PS1


# ------------------------------------------------------------------------------- A-M2

def _studio_cleanup_text() -> str:
    return _block("    # v0.181.354 (D62, A-M2): a Studio account this run no longer names (another account",
                  "    $studioReady = $false")


CLEANUP_STUBS = r"""
function Test-Exit([string]$What, [switch]$Soft) { if ($LASTEXITCODE -ne 0) { Die "$What failed (exit $LASTEXITCODE)" } }
function Assert-NoReparse([string]$Path, [string]$Who = 'the lanes account') { Rec "walk $(Split-Path -Leaf $Path) ($Who)" }
function Assert-OneName([string]$Path, [string]$Who = 'another account') { Rec "one-name $(Split-Path -Leaf $Path)" }
function Stop-SignInClientOf([string]$Venv, [string]$Sid) { Rec "stop-client $Sid"; return $true }
function Get-ScheduledTask { param([string]$TaskName) if ($env:HAS_TASK) { Rec "get-task $TaskName"; return [pscustomobject]@{ TaskName = $TaskName } } }
function Stop-ScheduledTask { param([string]$TaskName) Rec "stop-task $TaskName" }
function Unregister-ScheduledTask { param([string]$TaskName, [switch]$Confirm) Rec "unregister $TaskName" }
function Get-LocalAccountName([string]$Sid) { return [string]$env:OLDNAME }
$venv = 'C:\Foundry\venv'
$slotDir = $env:SLOT
$slotJson = Join-Path $slotDir 'slot.json'
"""


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_studio_account_no_longer_named_loses_its_grants_client_and_task(tmp_path, shell):
    slot = tmp_path / "studio-slot"
    (slot / "relay").mkdir(parents=True)
    pre = (HEAD + ICACLS + CLEANUP_STUBS +
           "$sj = @{ router = 'http://r:1'; studio_user = 'news'; studio_sid = 'S-new'; "
           "studio_user_prev = $env:PREV; studio_sid_prev = $env:PREVSID }\n"
           "$prevStudio = $env:PREV\n$oldStudioSid = $env:PREVSID\n")
    text = pre + _studio_cleanup_text() + "[Console]::Out.WriteLine('DONE')\n"
    env = {"SLOT": str(slot), "PREV": "olds", "PREVSID": STUDIO, "HAS_TASK": "1"}
    r = _run_ps(shell, tmp_path, text, env)
    assert "DONE" in r.stdout, r.stdout + r.stderr
    relay = str(slot / "relay")
    assert _stubs(r.stdout) == [
        f"stop-client {STUDIO}",
        "get-task Foundry Studio client",
        "stop-task Foundry Studio client",
        "unregister Foundry Studio client",
        "walk relay (the Studio account)",
        f"icacls {relay} /remove:g *{STUDIO} /T /L /C /Q",
    ], r.stdout
    assert "OK: the previous Studio account (olds) has no access to the relay folder any more" in r.stdout
    # v0.181.354 fix: the account itself is never changed, only named (OLDNAME unset here)
    assert "stays enabled" not in r.stdout
    sj = json.loads((slot / "slot.json").read_text(encoding="utf-8"))
    assert sj["studio_user"] == "news" and "studio_user_prev" not in sj and "studio_sid_prev" not in sj
    # a failure stops the run and slot.json keeps the old account for the next run
    (slot / "slot.json").unlink()
    r = _run_ps(shell, tmp_path, text, {**env, "ICACLS_RC": "5"})
    assert r.returncode == 1 and "DIE: icacls" in r.stdout and "previous Studio account olds" in r.stdout
    assert not (slot / "slot.json").exists() and "DONE" not in r.stdout
    # an account that is gone (no SID): its task goes, nothing else can be named
    r = _run_ps(shell, tmp_path, text, {**env, "PREVSID": "", "HAS_TASK": ""})
    assert _stubs(r.stdout) == [] and "WARN: the previous Studio account (olds) could not be found" in r.stdout
    assert "studio_user_prev" not in json.loads((slot / "slot.json").read_text(encoding="utf-8"))
    # nothing to take away: nothing runs
    (slot / "slot.json").unlink()
    r = _run_ps(shell, tmp_path, text, {**env, "PREV": "", "PREVSID": ""})
    assert _stubs(r.stdout) == [] and "DONE" in r.stdout and not (slot / "slot.json").exists()


def test_the_studio_account_is_kept_in_slot_json_and_cleaned_before_its_task_is_made_again():
    assert '$sj.studio_user = $(if ($studio) { $studio.Name } else { "" })' in PS1
    assert '$sj.studio_sid = $(if ($studio) { $studio.Sid } else { "" })' in PS1
    assert "if ($oldStudioSid -or $prevStudio) { $sj.studio_user_prev = $prevStudio; $sj.studio_sid_prev = $oldStudioSid }" in PS1
    write = PS1.index("[IO.File]::WriteAllText($slotJson, ($sj | ConvertTo-Json), $Utf8)")
    assert PS1.index("$sj.studio_sid = ") < write
    clean = PS1.index("    # v0.181.354 (D62, A-M2): a Studio account this run no longer names (another account")
    assert PS1.index('Say "5/8') < clean < PS1.index('Register-ScheduledTask -TaskName "Foundry Studio client"')
    blk = _studio_cleanup_text()
    assert blk.index('Assert-NoReparse $oldRelay "the Studio account"') < \
        blk.index('& icacls $oldRelay /remove:g "*$oldStudioSid" /T /L /C /Q | Out-Null') < blk.index("Test-Exit")
    assert "LASTEXITCODE = 0" not in blk
    # its client stops at the move too
    up = PS1[PS1.index("if ($running -and (Get-ExactTag $app)"):PS1.index("Read-Pins (Join-Path $app")]
    assert "if ($oldStudioSid) { $null = Stop-SignInClientOf $venv $oldStudioSid }" in up


# ------------------------------------------------------------------------------- old lanes account

def _lanes_cleanup_text() -> str:
    return _block("    if ($oldLanesSid) {\n        $mirrorsNow",
                  "    # ------------------------------------------------------------------------------ 8. ready")


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_an_earlier_lanes_account_loses_every_grant_and_a_failure_stops_the_run(tmp_path, shell):
    slot = tmp_path / "studio-slot"
    for n in ("work", "state", "rokit", "relay", "AnimalUprising.git", "foundry.git"):
        (slot / n).mkdir(parents=True)
    (tmp_path / "lanes").mkdir()
    (tmp_path / "secrets").mkdir()
    (slot / "slot-key.txt").write_text("k", encoding="utf-8")
    pre = (HEAD + ICACLS + CLEANUP_STUBS +
           "$lanes = $env:LANES_DIR\n$sec = $env:SEC\n"
           "$workDir = Join-Path $slotDir 'work'\n$stateDir = Join-Path $slotDir 'state'\n$rokitHome = Join-Path $slotDir 'rokit'\n"
           "$keyFile = Join-Path $slotDir 'slot-key.txt'\n$lanesKeyFile = Join-Path $slotDir 'lanes-key.txt'\n"
           "$LanesUser = 'newlanes'\n$prevLanes = 'oldlanes'\n$oldLanesSid = $env:OLDSID\n"
           "$sj = @{ router = 'http://r:1'; lanes_user = 'newlanes'; lanes_user_prev = 'oldlanes' }\n")
    text = pre + _lanes_cleanup_text() + "[Console]::Out.WriteLine('DONE')\n"
    env = {"SLOT": str(slot), "LANES_DIR": str(tmp_path / "lanes"), "SEC": str(tmp_path / "secrets"), "OLDSID": OLD}
    r = _run_ps(shell, tmp_path, text, env)
    assert "DONE" in r.stdout, r.stdout + r.stderr
    removed = [c.split(" /remove:g")[0][len("icacls "):] for c in _stubs(r.stdout) if c.startswith("icacls ")]
    assert removed == [str(tmp_path / "lanes"), str(slot / "work"), str(slot / "state"), str(slot / "rokit"),
                       str(tmp_path / "secrets"), str(slot / "slot-key.txt"), str(slot / "relay"),
                       str(slot / "AnimalUprising.git")], r.stdout
    assert all(c.endswith(f"/remove:g *{OLD} /T /L /C /Q") for c in _stubs(r.stdout) if c.startswith("icacls "))
    assert "OK: the previous lanes account (oldlanes) has no access to the lane store, the game copies and mirrors" in r.stdout
    assert "no longer logs in over ssh" in r.stdout
    assert "lanes_user_prev" not in json.loads((slot / "slot.json").read_text(encoding="utf-8"))
    # a failure is no longer thrown away: the run stops, slot.json keeps the old account
    (slot / "slot.json").unlink()
    r = _run_ps(shell, tmp_path, text, {**env, "ICACLS_RC": "5", "ICACLS_FAIL": "AnimalUprising"})
    assert r.returncode == 1 and "DIE: icacls" in r.stdout and "previous lanes account oldlanes" in r.stdout
    assert "has no access" not in r.stdout and not (slot / "slot.json").exists()


# ------------------------------------------------------------------------------- fix round 1

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_previous_studio_account_is_named_with_the_commands_to_disable_it(tmp_path, shell):
    # v0.181.354 fix: as for an earlier lanes account, a Studio account no longer named stays
    # enabled and in Remote Desktop Users: the run says so and prints the commands, never runs them
    slot = tmp_path / "studio-slot"
    (slot / "relay").mkdir(parents=True)
    pre = (HEAD + ICACLS + CLEANUP_STUBS +
           "function net { Rec \"net $($args -join ' ')\" }\n"
           "$sj = @{ router = 'http://r:1'; studio_user = 'news'; studio_sid = 'S-new'; "
           "studio_user_prev = $env:PREV; studio_sid_prev = $env:PREVSID }\n"
           "$prevStudio = $env:PREV\n$oldStudioSid = $env:PREVSID\n")
    text = pre + _studio_cleanup_text() + "[Console]::Out.WriteLine('DONE')\n"
    env = {"SLOT": str(slot), "PREV": "olds", "PREVSID": STUDIO, "HAS_TASK": "1", "OLDNAME": "olds"}
    r = _run_ps(shell, tmp_path, text, env)
    assert "DONE" in r.stdout, r.stdout + r.stderr
    warn = [ln for ln in r.stdout.splitlines() if ln.startswith("WARN: the previous Studio account")]
    assert warn == ["WARN: the previous Studio account (olds) stays enabled and in Remote Desktop Users, and its "
                    "profile may still hold the earlier owner's Roblox sign-in: disable it (net user olds /active:no) "
                    "and take it out of Remote Desktop Users (net localgroup \"Remote Desktop Users\" olds /delete), "
                    "or remove it"], r.stdout
    assert not any(c.startswith("net ") for c in _stubs(r.stdout))       # nothing changes the account
    assert r.stdout.index("OK: the previous Studio account (olds) has no access") < r.stdout.index(warn[0])
    # its SID's current name is the one named (renamed since: the new name), quoted with a space
    (slot / "slot.json").unlink()
    r = _run_ps(shell, tmp_path, text, {**env, "OLDNAME": "old s"})
    assert "(net user \"old s\" /active:no)" in r.stdout, r.stdout
    assert "(net localgroup \"Remote Desktop Users\" \"old s\" /delete)" in r.stdout
    # no account of this PC has its SID now (removed, or the name made again for another
    # account): nothing to disable, and never a command naming another account
    (slot / "slot.json").unlink()
    r = _run_ps(shell, tmp_path, text, {**env, "OLDNAME": ""})
    assert "DONE" in r.stdout and "stays enabled" not in r.stdout and "net user" not in r.stdout
    # an account that could not be found at all: only the "could not be found" line
    (slot / "slot.json").unlink()
    r = _run_ps(shell, tmp_path, text, {**env, "PREVSID": ""})
    assert "could not be found" in r.stdout and "stays enabled" not in r.stdout
    # a failed grant removal stops the run before the line
    (slot / "slot.json").unlink()
    r = _run_ps(shell, tmp_path, text, {**env, "ICACLS_RC": "5"})
    assert r.returncode == 1 and "stays enabled" not in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_previous_studio_accounts_name_is_this_pcs_own_account_by_its_sid(tmp_path, shell):
    text = (HEAD + _fn("Get-LocalAccountName") +
            "$me = [Security.Principal.WindowsIdentity]::GetCurrent()\n"
            "$exp = if ($me.Name.StartsWith(\"$env:COMPUTERNAME\\\")) { $me.Name.Split('\\')[1] } else { '' }\n"
            "foreach ($s in @('', 'S-1-5-18', 'S-1-5-32-544', 'S-1-5-21-1-2-3-999999', 'not a sid')) {\n"
            "    [Console]::Out.WriteLine(\"[$s]=[$(Get-LocalAccountName $s)]\")\n"
            "}\n"
            "[Console]::Out.WriteLine(\"ME=[$(Get-LocalAccountName $me.User.Value)] EXP=[$exp]\")\n")
    r = _run_ps(shell, tmp_path, text)
    out = r.stdout
    for s in ("", "S-1-5-18", "S-1-5-32-544", "S-1-5-21-1-2-3-999999", "not a sid"):
        assert f"[{s}]=[]" in out, out + r.stderr                        # SYSTEM, a group, none
    me = [ln for ln in out.splitlines() if ln.startswith("ME=")][0]
    got, exp = me[len("ME=["):].split("] EXP=[")
    assert got == exp.rstrip("]"), me


def _move_text() -> str:
    return _block("        if ($running -and (Get-ExactTag $app) -ne \"v$version\") {",
                  "        & git -C $app fetch -q --tags $Repo")


MOVE_STUBS = r"""
function Get-ExactTag([string]$Dir) { return 'v0.181.353' }
function FakeBash { Rec "bash $($args -join ' ')"; $global:LASTEXITCODE = [int]$env:IDLE_RC }
function Stop-SignInClient([string]$Venv, [string]$Sid = '') { Rec "stop-signin $Sid"; return $true }
function Stop-SignInClientOf([string]$Venv, [string]$Sid) { Rec "stop-client $Sid"; return $true }
function Stop-ScheduledTask { param([string]$TaskName) Rec "stop-task $TaskName" }
$bash = 'FakeBash'
$Root = $env:FROOT
$venv = 'C:\Foundry\venv'
$app = 'C:\Foundry\app'
$version = '0.181.354'
$running = $true
$lanesAcct = @{ Sid = 'S-lanes' }
$oldLanesSid = ''
$oldStudioSid = ''
$studio = $null
"""


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_move_says_what_the_idle_check_waits_for_and_what_the_restart_stops(tmp_path, shell):
    # v0.181.354 fix (B-07a/A-L2): foundry-slot idle counts only the admin's processes, so the
    # move's texts name what it waits for (gates and reseeds) and that a lane or Studio MCP
    # session of the same owner is stopped by the restart
    (tmp_path / "bin").mkdir()
    stand_in(tmp_path / "bin" / "foundry-slot", "#!/bin/bash\n")
    text = HEAD + MOVE_STUBS + _move_text() + "[Console]::Out.WriteLine(\"DONE running=$running\")\n"
    env = {"FROOT": str(tmp_path), "IDLE_RC": "1"}
    r = _run_ps(shell, tmp_path, text, env)
    assert r.returncode == 1, r.stdout + r.stderr
    die = [ln for ln in r.stdout.splitlines() if ln.startswith("DIE: ")]
    assert die == ["DIE: the slot is busy (a gate or a reseed runs: its busy marker, or a process of this account; "
                   "or foundry-slot idle failed): run this again (-Repair) when it is idle. Foundry was not moved"], r.stdout
    assert "lane's session" not in r.stdout and "Studio's MCP" not in r.stdout   # no longer counted
    assert _stubs(r.stdout) == [f"bash -lc '{(tmp_path / 'bin' / 'foundry-slot').as_posix()}' idle"], r.stdout
    # idle: the warning comes before anything stops, then the clients stop for the move
    r = _run_ps(shell, tmp_path, text, {**env, "IDLE_RC": "0"})
    assert "DONE running=False" in r.stdout, r.stdout + r.stderr
    warn = [ln for ln in r.stdout.splitlines() if ln.startswith("WARN: ")]
    assert warn == ["WARN: the Foundry Clients restart now to move Foundry to v0.181.354: the idle check waits only "
                    "for gates and reseeds (their busy markers and the slot lock), so a lane session or a Studio MCP "
                    "session of this slot's owner that runs now is stopped by the restart (run this when the slot is "
                    "idle)"], r.stdout
    st = _stubs(r.stdout)
    assert st[0].startswith("bash -lc ") and st[1] == "stop-signin S-lanes", st
    assert r.stdout.index(warn[0]) < r.stdout.index("STUB stop-signin S-lanes")
    # the installer's own help says it too
    head = PS1[:PS1.index("#>")]
    assert "A lane session or a Studio MCP session that runs then is stopped by the restarts" in head


# ------------------------------------------------------------------------------- fix A354-6

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_fix354_slot_json_values_ending_in_a_newline_are_refused(tmp_path, shell):
    """.NET's $ also matches before a last newline: every slot.json form ends in \\z, so a value
    with a newline at its end stops the run like any other wrong form."""
    good = {"router": "http://192.168.0.10:11435/", "fingerprint": FP, "lanes_user": "slotlanes",
            "studio_user": "slotstudio", "studio_sid": STUDIO}
    nl = {"router": "http://192.168.0.10:11435\n", "fingerprint": FP + "\n", "lanes_user": "slotlanes\n",
          "lanes_user_prev": "oldlanes\n", "studio_user": "slotstudio\n", "studio_user_prev": "olds\n",
          "studio_sid": STUDIO + "\n", "studio_sid_prev": OLD + "\n"}
    files = []
    d = tmp_path / "good"
    d.mkdir()
    (d / "slot.json").write_text(json.dumps(good), encoding="utf-8")
    files.append(str(d / "slot.json"))
    for key, value in nl.items():
        d = tmp_path / key
        d.mkdir()
        (d / "slot.json").write_text(json.dumps({**good, key: value}), encoding="utf-8")
        files.append(str(d / "slot.json"))
    r = _run_ps(shell, tmp_path, _sj_script(), {"SJ_FILES": "|".join(files)})
    got = {ln.split(" ", 2)[1]: ln.split(" ", 2)[2] for ln in r.stdout.splitlines() if ln.startswith("CASE ")}
    assert len(got) == len(nl) + 1, r.stdout + r.stderr
    assert got["good"].startswith("router=http://192.168.0.10:11435/;"), got["good"]
    for key in nl:
        assert got[key].startswith("DIE: ") and f"its {key} is not of the expected form" in got[key], (key, got[key])
    # the text: every form of Read-SlotJson ends in \z, none in $
    f = _fn("Read-SlotJson")
    forms = re.findall(r"'\^[^']*'", f)
    assert len(forms) == 4, forms
    assert all(x.endswith("\\z'") for x in forms) and not any(x.endswith("$'") for x in forms), forms


# ------------------------------------------------------------------------------- fix A354-5

def test_fix354_the_scripts_release_is_written_only_at_the_end_of_a_complete_run():
    """bin\\.release (the scripts' release foundry-slot status prints, the coordinator reads and the
    router's move gate trusts) is removed in step 5 before the scripts are replaced and written
    only after everything else, right before the complete-run mark: a run that stops on the way
    shows "scripts: unknown", never this release."""
    assert PS1.count('".release"') == 1
    rf = '$releaseFile = Join-Path $bin ".release"'
    rm = ("if (Test-Path -LiteralPath $releaseFile) { Remove-Item -LiteralPath $releaseFile -Force "
          "-ErrorAction Stop }")
    wr = '[IO.File]::WriteAllText($releaseFile, "$version`n", $Utf8)'
    for t in (rf, rm, wr):
        assert PS1.count(t) == 1, t
    assert PS1.count("WriteAllText($releaseFile") == 1
    try_at, fin = PS1.index("\ntry {"), PS1.index("\n} finally {")
    i_bin = PS1.index('$bin = Join-Path $Root "bin"')
    i_rf, i_rm, i_wr = PS1.index(rf), PS1.index(rm), PS1.index(wr)
    first_copy = PS1.index("Copy-Item -Force", i_bin)
    assert try_at < i_bin < i_rf < i_rm < first_copy
    # every later step comes before the write: the secrets, the client, ready, the lanes key,
    # the doctor; then the complete-run mark, then nothing but the finally
    later = ['Say "6/8 secrets"', 'Say "7/8 the Foundry Client', 'Say "8/8 ready"',
             "Write-Private $lanesKeyFile", 'Test-Exit "doctor --platform" -Soft']
    for t in later:
        assert i_rm < PS1.index(t) < i_wr, t
    i_mark = PS1.index("-Name CompleteRun -Value $version")
    assert i_wr < i_mark < fin
    between = PS1[i_wr:i_mark]
    assert "Invoke-" not in between and "Die " not in between and "Test-Exit" not in between
    # the old place (step 5's write) is gone
    assert '(Join-Path $bin ".release"), "$version' not in PS1
    step5 = PS1[PS1.index('Say "5/8'):PS1.index('Say "6/8')]
    assert "WriteAllText($releaseFile" not in step5


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_fix354_a_run_that_stops_after_step_5_leaves_no_release(tmp_path, shell):
    """Step 5's removal and the end's write, cut from the installer: an old release goes before
    the scripts are replaced, a stop after that leaves none, and only the end writes this one."""
    rm_lines = _block("    $releaseFile = Join-Path $bin", "    Copy-Item -Force")
    wr_line = _block("    [IO.File]::WriteAllText($releaseFile", "\n") + "    Ok \"release $version in $releaseFile\"\n"
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / ".release").write_bytes(b"0.181.353\n")
    head = HEAD + f"$bin = '{bin_}'\n$version = '0.181.354'\n"
    r = _run_ps(shell, tmp_path, head + rm_lines + "throw 'stopped in step 6'\n" + wr_line, name="a.ps1")
    assert r.returncode != 0 and "stopped in step 6" in r.stdout + r.stderr
    assert not (bin_ / ".release").exists()
    # no old one (a first run): nothing to remove, no error
    r = _run_ps(shell, tmp_path, head + rm_lines + "[Console]::Out.WriteLine('STEP5 OK')\n", name="b.ps1")
    assert r.returncode == 0 and "STEP5 OK" in r.stdout, r.stdout + r.stderr
    # the run went to the end
    (bin_ / ".release").write_bytes(b"0.181.353\n")
    r = _run_ps(shell, tmp_path, head + rm_lines + wr_line, name="c.ps1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (bin_ / ".release").read_bytes() == b"0.181.354\n"
    assert f"OK: release 0.181.354 in {bin_}" in r.stdout
