"""v0.181.363 (phase 8 R5b): install/workstation.ps1 and install/slot.ps1 get Foundry from the
router's release sources, through the block every installer shares (install/release-fetch.py).

The installers never run here. The sections that read the answer, check the specs and clone or
fetch Foundry are cut from their text and run with -File under both PowerShells, beside the
scripts' own functions and helper (api.py). Outside commands are recording stand-ins: git (it
only records for the golden runs, and runs the real git on the test's own repositories otherwise),
py, the slot lock, the client stops and the client's port. `py.cmd` on PATH records how the block
is started and runs it with this test's Python. "GitHub" is a web server on 127.0.0.1 (the block's
GITHUB constant rewritten in a copy of the text), the LAN copy a TLS server with a throwaway
certificate behind the read account (tests/client/test_release_source_r4_v361.py's stand-ins)."""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.client.test_release_source_r4_v361 import (BASIC, GH_REPO, LAN_REPO, TOKEN, USER, Web,
                                                      cert, publish)
from tests.client.test_selfupdate_v257 import commit, g, release
from tests.test_installer_d62b_v354 import HEAD, SHELLS, _stubs, needs_ps
from tests.test_installer_sig_ps1_r2a_v358 import CONSTS, KEYGEN, SYSDIR, Keys, needs_kg
from tests.test_installer_v355 import _last, _run_args
from tests.release_key import unpinned
from tests.stand_in import stand_in

ROOT = Path(__file__).resolve().parents[1]
BLOCK = (ROOT / "install" / "release-fetch.py").read_text(encoding="utf-8")
NEW = {n: unpinned((ROOT / "install" / f"{n}.ps1").read_text(encoding="utf-8")) for n in ("workstation", "slot")}
SCRIPTS = ("workstation", "slot")
DEFAULT = "https://github.com/Vipast82/foundry-router.git"
PIN = ":".join(["AB"] * 32)
GITHUB_ROW = {"id": "github", "kind": "github", "repo": GH_REPO, "git_url": DEFAULT, "cert_sha256": ""}
FORK = "someone/foundry-router"
FORK_ROW = {**GITHUB_ROW, "repo": FORK, "git_url": f"https://github.com/{FORK}.git"}
NOTE = ("WARN: the router names a LAN copy, but its answer did not come over https with its certificate "
        "pinned or trusted: only GitHub is used (give the router's https address)")
VER = "0.1.2"
WORK_GONE = "    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue\n"
REALGIT = shutil.which("git")
both = pytest.mark.parametrize("script", SCRIPTS)
shells = pytest.mark.parametrize("shell", SHELLS)


def _old(script: str) -> str:
    r = subprocess.run(["git", "-C", str(ROOT), "show", f"v0.181.362:install/{script}.ps1"], capture_output=True)
    return r.stdout.decode("utf-8") if r.returncode == 0 else ""


# ------------------------------------------------------------------ the pieces of the text

def _cut(text: str, start: str, end: str) -> str:
    a = text.index(start)
    return text[a:text.index(end, a)]


def _fn(text: str, name: str) -> str:
    m = re.search(rf"^function {re.escape(name)}\b[^\n]*\n", text, re.M)
    first = m.group(0)
    if first.count("{") == first.count("}"):
        return first
    return text[m.start():text.index("\n}\n", m.start()) + 3]


def _here(text: str, var: str) -> str:
    """The line(s) `$var = @' ... '@`."""
    a = text.index(f"\n${var} = @'\n") + 1
    return text[a:text.index("\n'@\n", a) + 4]


def _params(text: str) -> str:
    return _cut(text, "[CmdletBinding()]\nparam(", "\n)\n") + "\n)\n"


def _fetch_fns() -> str:
    t = NEW["slot"]
    return _fn(t, "Invoke-Fed") + _fn(t, "Find-SshKeygen") + _fn(t, "Read-ReleaseSources")


COMMON = r"""
$work = $env:T_WORK
$api = Join-Path $work 'api.py'
[IO.File]::WriteAllText($api, $Helper, $Utf8)
function git {
    Rec ('git ' + ($args -join ' '))
    if ($env:T_REAL) { & $env:T_REALGIT @args; return }
    $global:LASTEXITCODE = 0
    if ($args -contains 'describe') { return $env:T_AT }
}
function py {
    if ([string]$args[1] -eq $api) { & $env:T_PYTHON $api ([string]$args[2]) ([string]$args[3]); return }
    $has = ''
    if ($env:PYTHONPATH) { $has = ' copy=' + [string](Test-Path -LiteralPath (Join-Path $env:PYTHONPATH 'kept.py')) }
    Rec ('py ' + ($args -join ' ') + $has)
    $global:LASTEXITCODE = 0
}
function Test-Exit([string]$What, [switch]$Soft) {
    if ($LASTEXITCODE -ne 0) { if ($Soft) { Warn "$What (exit $LASTEXITCODE)" } else { Die "$What failed (exit $LASTEXITCODE)" } }
}
function Fetched { return ' fetched=' + [string](Test-Path -LiteralPath (Join-Path $work 'release.git')) }
"""

SLOT_STUBS = r"""
$answer = Join-Path $work 'enroll.json'
Copy-Item -LiteralPath $env:T_ANSWER -Destination $answer -Force
$Router = $env:T_ROUTER
$Root = $env:T_ROOT
$slotDir = Join-Path $Root 'studio-slot'
$slotJson = Join-Path $slotDir 'slot.json'
$keyFile = 'KEYFILE'; $keysChanged = [bool]$env:T_CODED
$lastComplete = $env:T_COMPLETE
$bash = 'FakeBash'
$lanesAcct = @{ Sid = 'S-lanes' }; $studio = $null; $studioStopped = $false
$oldLanesSid = ''; $oldStudioSid = ''; $prevLanes = ''; $prevStudio = ''
$stopLeft = 'Nothing else changed (the enrolment stays)'
function Enter-SlotLock { Rec ('lock' + (Fetched)); return $true }
function FakeBash { Rec "bash $($args -join ' ')"; $global:LASTEXITCODE = 0 }
function Stop-SignInClient([string]$Venv, [string]$Sid = '') { Rec "stop-signin $Sid$(Fetched)"; return $true }
function Stop-SignInClientOf([string]$Venv, [string]$Sid) { Rec "stop-client $Sid"; return $true }
function Stop-ScheduledTask { param([string]$TaskName) Rec "stop-task $TaskName" }
# (a stand-in here too: the real one loads Windows' module, whose Stop-ScheduledTask takes the place of the one above)
function Get-ScheduledTask { param([string]$TaskName) return @{ State = $(if ($env:T_RUNNING) { 'Running' } else { 'Ready' }) } }
$StoppedTasks = New-Object System.Collections.ArrayList
function Invoke-WebRequest {
    param([switch]$UseBasicParsing, [int]$TimeoutSec, [Parameter(Position = 0)][string]$Uri)
    if (-not $env:T_RUNNING) { throw 'refused' }
}
$slot = [string](Invoke-Helper @("get", "slot"))
$project = [string](Invoke-Helper @("get", "project"))
$version = [string](Invoke-Helper @("get", "router_version"))
$pinned = [string](Invoke-Helper @("get", "tls_pinned"))
"""

WS_STUBS = r"""
function Protect-Root([string]$Path) { New-Item -ItemType Directory -Force -Path $Path | Out-Null }   # tests/test_root_rights_v372.py
$Router = $env:T_ROUTER
$Root = $env:T_ROOT
$enrollFile = Join-Path $work 'enroll.json'
$app = Join-Path $Root 'app'
$venv = Join-Path $Root 'venv'
$py = 'FakePy'
$enrolled = $true
function FakePy {
    Rec ('fakepy ' + ($args -join ' '))
    if ($args -contains 'fetch') { Copy-Item -LiteralPath $env:T_ANSWER -Destination $enrollFile -Force }
    $global:LASTEXITCODE = 0
}
function Test-Client { Rec ('client?' + (Fetched)); return [bool]$env:T_RUNNING }
"""


def _text(script: str, text: str, block: str | None = None) -> str:
    """The run: the script's own sections, with `block` for the embedded one."""
    new = "$repoGiven = " in text
    here = _here(NEW[script], "ReleaseFetch")
    if block is not None:
        here = "$ReleaseFetch = @'\n" + block.rstrip("\n") + "\n'@\n"
    pre = (_params(text) + HEAD + here + _here(text, "Helper") + CONSTS + _fn(text, "Format-Shown")
           + _fetch_fns() + _fn(text, "Get-ExactTag") + _fn(text, "Invoke-Helper") + COMMON)
    given = re.search(r"^\$repoGiven = [^\n]*\n", text, re.M).group(0) if new else ""
    if script == "slot":
        pre += SLOT_STUBS
        a = ("    # v0.181.363 (R5b): the router's release sources, read once" if new else
             "    # v0.181.347 (D60): the lanes account's keys (slot-keys-win.py keeps them)")
        body = (_cut(text, a, '    Ok "slot $slot for $project; key in')
                + _cut(text, "    # ------------------------------------------------------------------------- 2b. the specs",
                       "    # ------------------------------------------------------------------------------ 3. ssh")
                + _cut(text, '    $app = Join-Path $Root "app"\n    $venv', '    Read-Pins (Join-Path $app "install'))
    else:
        pre += WS_STUBS
        if new:
            given += re.search(r"^\$origin = \$Repo\b[^\n]*\n", text, re.M).group(0)
        body = _cut(text, "    # ------------------------------------------------------------------------------ 2. enroll",
                    '    Read-Pins (Join-Path $app "install')
    assert WORK_GONE in text
    return (pre + given + "try {\n" + body + "    [Console]::Out.WriteLine(\"DONE Repo=$Repo\")\n"
            + "} finally {\n" + WORK_GONE + "    Rec 'finally'\n}\nexit 0\n")


SPY = r'''
import json, os, sys
raw = sys.stdin.buffer.read()
with open(os.environ["T_SPY"], "w", encoding="ascii") as f:
    json.dump({"argv": sys.argv[1:], "stdin": raw.decode("latin-1"), "env": dict(os.environ), "cwd": os.getcwd()}, f)
sys.stdout.buffer.write(os.environ["T_OUT"].encode())
sys.stderr.buffer.write(os.environ["T_ERR"].encode())
rc = int(os.environ["T_RC"])
if rc == 0:
    os.mkdir(sys.argv[2])
    open(os.path.join(sys.argv[2], "HEAD"), "w").close()
sys.exit(rc)
'''

SHIM = r'''
import json, os, subprocess, sys
with open(os.environ["T_SHIM"], "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
assert sys.argv[1] == "-3.12"
sys.exit(subprocess.call([sys.executable, *sys.argv[2:]]))
'''


class Run:
    def __init__(self, tmp: Path, script: str, shell: str, work: str = "work"):
        self.tmp, self.script, self.shell = tmp, script, shell
        self.root, self.workdir = tmp / "Foundry", tmp / work
        self.bin = tmp / "bin"
        self.bin.mkdir()
        (self.bin / "shim.py").write_text(SHIM, encoding="utf-8")
        (self.bin / "py.cmd").write_text(f'@"{sys.executable}" "{self.bin / "shim.py"}" %*\n', encoding="utf-8")
        self.shim, self.spyfile, self.answer = tmp / "shim.log", tmp / "spy.json", tmp / "answer.json"
        self.reset()

    def reset(self, app: bool = False, done: bool = False):
        for d in (self.root, self.workdir):
            if d.exists():
                subprocess.run(["cmd", "/c", "rmdir", "/s", "/q", str(d)], check=True)
        for f in (self.shim, self.spyfile):
            f.unlink(missing_ok=True)
        self.workdir.mkdir()
        if self.script == "slot" or app:
            (self.root / "studio-slot").mkdir(parents=True)      # locked and made before the sources
        if app:                                                  # Foundry is here already
            (self.root / "app" / ".git").mkdir(parents=True)
            (self.root / "bin").mkdir()
            stand_in(self.root / "bin" / "foundry-slot", "#!/bin/bash\n")
            (self.root / "venv" / "Scripts").mkdir(parents=True)
            shutil.copy(r"C:\Windows\System32\HOSTNAME.EXE", self.root / "venv" / "Scripts" / "python.exe")
            (self.root / "app" / "foundry_client").mkdir()
            (self.root / "app" / "foundry_client" / "slot_specs.py").write_text("")

    def run(self, text: str, sources, *args, pinned: str = PIN, router: str = "", unattended=False, **env):
        self.workdir.mkdir(exist_ok=True)
        doc = {"kind": self.script, "slot": "slot-9", "project": "game", "router_version": VER}
        if pinned is not None:
            doc["tls_pinned"] = pinned
        if sources is not None:
            doc["release_sources"] = sources if isinstance(sources, dict) else \
                {"contract": "foundry.release_source.v1", "release": VER, "sources": sources}
        self.answer.write_text(json.dumps(doc), encoding="utf-8")
        router = router or ("https://127.0.0.1:1" if pinned else "http://127.0.0.1:1")
        a = ["-Repair"] + ["-LanesUser", "slotlanes"] * (self.script == "slot")
        a += ["-Unattended"] * unattended + list(args)
        if self.script == "workstation" and pinned and "-Fingerprint" not in args:
            a += ["-Fingerprint", pinned]
        base = {"T_WORK": str(self.workdir), "T_ROOT": str(self.root), "T_ANSWER": str(self.answer),
                "T_ROUTER": router, "T_PYTHON": sys.executable, "T_REALGIT": REALGIT, "T_REAL": "", "T_AT": "",
                "T_RUNNING": "", "T_COMPLETE": "", "T_CODED": "", "T_SHIM": str(self.shim), "T_SPY": str(self.spyfile),
                "T_OUT": "", "T_ERR": "", "T_RC": "0", "FOUNDRY_REPO": "", "FOUNDRY_ALLOW_UNVERIFIED": "",
                "PYTHONPATH": "", "PYTHONIOENCODING": "utf-8",
                "PATH": f"{self.bin};{os.environ['PATH']}"}
        r = _run_args(self.shell, self.tmp, text, a, {**base, **env})
        assert not self.workdir.exists(), "the private folder stays behind"
        for out in (r.stdout, r.stderr, *_run_files(self)):
            assert TOKEN not in out and BASIC[6:] not in out
        return r

    def spy(self) -> dict:
        return json.loads(self.spyfile.read_text(encoding="ascii"))

    def starts(self) -> list:
        return [json.loads(x) for x in self.shim.read_text(encoding="utf-8").splitlines()] if self.shim.exists() else []


def _run_files(run: Run):
    """Everything a run left: how the block was started, and every file under C:\\Foundry."""
    if run.shim.exists():
        yield run.shim.read_text(encoding="utf-8")
    for p in run.root.rglob("*") if run.root.exists() else []:
        if p.is_file() and p.name != "python.exe":
            yield p.read_bytes().decode("latin-1")


def _cmds(r) -> list:
    return [x for x in _stubs(r.stdout) if x.startswith("git ")]


# ------------------------------------------------------------------ the text

@both
def test_the_embedded_block_is_the_shared_file_byte_for_byte(script):
    t = NEW[script]
    here = _here(t, "ReleaseFetch")
    assert t.count("$ReleaseFetch = @'") == 1
    assert here == "$ReleaseFetch = @'\n" + BLOCK.rstrip("\n") + "\n'@\n"
    # nothing in it ends the here-string early, and the script stays plain ASCII with LF
    assert not [x for x in BLOCK.splitlines() if x.startswith("'@")]
    raw = (ROOT / "install" / f"{script}.ps1").read_bytes().replace(b"\r\n", b"\n")
    assert raw.isascii() and b"\r" not in raw
    # written with its last line end, so the file is the same too
    assert '[IO.File]::WriteAllText($file, $ReleaseFetch + "`n"' in t


def test_the_functions_are_the_same_text_in_both_scripts():
    for name in ("Invoke-Fed", "Find-SshKeygen", "Read-ReleaseSources"):
        assert _fn(NEW["slot"], name) == _fn(NEW["workstation"], name), name
    fn = _fn(NEW["slot"], "Read-ReleaseSources")
    # nothing of the caller's environment is read there, and the list is no argument
    assert "$env:" not in fn and "$List +" not in fn and "+ $List" not in fn
    for t in NEW.values():
        assert "this copy and its SHA256SUMS always come from GitHub" in t


@needs_ps
@shells
@both
def test_both_powershells_parse_the_scripts(shell, script):
    p = ROOT / "install" / f"{script}.ps1"
    cmd = ("$e = $null; $null = [System.Management.Automation.Language.Parser]::ParseFile("
           f"'{p}', [ref]$null, [ref]$e); $e | ForEach-Object {{ $_.Message }}; exit $e.Count")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@needs_ps
@shells
def test_a_program_is_fed_the_exact_bytes_in_a_utf8_console_too(tmp_path, shell):
    """PowerShell 5.1 writes the console encoding's byte-order mark first (chcp 65001); a
    signature is over the exact bytes."""
    p = tmp_path / "t.ps1"
    p.write_text(f"""{_fn(NEW["slot"], "Invoke-Fed")}
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($true)
$n = [Console]::InputEncoding.GetPreamble().Length
$r = Invoke-Fed '{sys.executable}' '-c "import sys; print(sys.stdin.buffer.read().hex())"' ([byte[]](1, 2, 255))
"$n $($r[0]) $($r[2])".Trim()
[Console]::InputEncoding.GetPreamble().Length
""", encoding="utf-8-sig")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(p)],
                       capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    assert r.stdout.split() == ["3", "0", "0102ff", "3"], r.stdout + r.stderr


@needs_ps
@shells
@pytest.mark.parametrize("stored,args,want", [
    (True, [], "https://r:1 ab"), (False, [], "http://b:2 -"),
    (True, ["-Router", "http://c:3"], "http://c:3 -"),
    (True, ["-Router", "https://d:4", "-Fingerprint", "cd"], "https://d:4 cd")])
def test_a_workstation_repair_hands_the_stored_address_and_pin_to_the_routers_copy(
        tmp_path, shell, stored, args, want):
    t = NEW["workstation"]
    pick = _cut(t, "# the pinned https address it knows", "if (-not $Router) { $Router = Read-Host")
    hand = _cut(t, "                $params = @{} + $PSBoundParameters\n", "                exit $LASTEXITCODE")
    head = "param([string]$Router, [string]$Fingerprint, [switch]$Repair, [switch]$Matched)\n"
    (tmp_path / "copy.ps1").write_text(
        head + 'Write-Output "copy $Router $(if ($Fingerprint) { $Fingerprint } else { "-" }) $Repair $Matched"\n',
        encoding="utf-8-sig")
    e = {"backend_url": "http://b:2", **({"router_https": "https://r:1", "router_fingerprint": "ab"} if stored else {})}
    p = tmp_path / "t.ps1"
    p.write_text(head + f"$enrolled = '{json.dumps(e)}' | ConvertFrom-Json\n" + pick
                 + f"$new = '{tmp_path / 'copy.ps1'}'\n" + hand, encoding="utf-8-sig")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(p),
                        "-Repair", *args], capture_output=True, text=True)
    assert r.stdout.split("\n")[0].strip() == f"copy {want} True True", r.stdout + r.stderr


def test_the_slot_reads_the_sources_before_anything_is_written_locked_or_stopped():
    t = NEW["slot"]
    at = t.index("$from = Read-ReleaseSources $version $list")
    assert t.count("Read-ReleaseSources $version") == 1               # one run serves every copy
    for before in ("$routerLanes.ToLowerInvariant() -ne $sshLanes", 'if ($version -notmatch'):
        assert t.index(before) < at
    for after in ("[IO.File]::WriteAllText($slotJson", 'Invoke-Helper @("specs-file"', "$specSrc = Join-Path $work",
                  'Say "3/8 ssh', "if (-not (Enter-SlotLock)) {", "Stop-ScheduledTask -TaskName \"Foundry lanes client\"",
                  "& git clone -q $Repo $app"):
        assert at < t.index(after, t.index("# ------------------------------------------------------------------------------ 2. enroll")), after


# ------------------------------------------------------------------ as today (golden)

GOLDEN = {   # v0.181.362's git commands (PowerShell takes the bare -- of a stand-in function away)
    ("workstation", "fresh"): ["git -c advice.detachedHead=false clone -q --branch v0.1.2 " + DEFAULT + " {root}\\app"],
    ("workstation", "behind"): ["git -C {root}\\app describe --tags --exact-match",
                                "git -C {root}\\app fetch -q -f " + DEFAULT + " +refs/tags/v0.1.2:refs/tags/v0.1.2",
                                "git -C {root}\\app -c advice.detachedHead=false checkout -q --force v0.1.2"],
    ("workstation", "there"): ["git -C {root}\\app describe --tags --exact-match"],
    ("workstation", "running"): ["git -C {root}\\app describe --tags --exact-match"],
    ("slot", "fresh"): ["git -c advice.detachedHead=false clone -q --depth 1 --branch v0.1.2 " + DEFAULT + " {work}\\specs-src",
                        "git clone -q " + DEFAULT + " {root}\\app",
                        "git -C {root}\\app -c advice.detachedHead=false checkout -q v0.1.2"],
    ("slot", "behind"): ["git -C {root}\\app fetch -q --tags " + DEFAULT,
                         "git -C {root}\\app -c advice.detachedHead=false checkout -q v0.1.2"],
    ("slot", "running"): ["git -C {root}\\app describe --tags --exact-match",
                          "git -C {root}\\app fetch -q --tags " + DEFAULT,
                          "git -C {root}\\app -c advice.detachedHead=false checkout -q v0.1.2"]}
STATES = {"fresh": {}, "behind": {"T_AT": "v0.1.1", "T_COMPLETE": VER}, "there": {"T_AT": "v0.1.2", "T_COMPLETE": VER},
          "running": {"T_AT": "v0.1.1", "T_RUNNING": "1", "T_COMPLETE": VER}}
LOCAL_ROW = {"id": "local", "kind": "forgejo", "repo": LAN_REPO, "git_url": f"https://127.0.0.1:1/{LAN_REPO}.git",
             "cert_sha256": "ab" * 32, "read_user": USER, "read_token": TOKEN}


@needs_ps
@shells
@pytest.mark.parametrize("script,state", sorted(GOLDEN))
def test_golden_a_github_list_runs_todays_commands_and_prints_the_same(tmp_path, shell, script, state):
    run = Run(tmp_path, script, shell)
    old = _old(script)
    here = dict(root=run.root, work=run.workdir)
    want = [x.format(**here) for x in GOLDEN[script, state]]

    def go(text, sources, *args, **kw):
        run.reset(app=state != "fresh")
        return run.run(text, sources, *args, **STATES[state], **kw)

    first = None
    if old:
        first = go(_text(script, old), None)
        assert first.returncode == 0 and _cmds(first) == want, first.stdout + first.stderr
    new = _text(script, NEW[script])
    for sources, kw, note in ((None, {}, 0), ([GITHUB_ROW], {}, 0), ([], {}, 0), ({"sources": "x"}, {}, 0),
                              # plain http: neither a LAN copy nor another repository counts
                              ([FORK_ROW, GITHUB_ROW], {"pinned": ""}, 0),
                              ([LOCAL_ROW, GITHUB_ROW], {"pinned": ""}, 1)):
        r = go(new, sources, **kw)
        assert r.returncode == 0 and _cmds(r) == want, r.stdout + r.stderr
        # the block ran only where Foundry is cloned or fetched, and printed its note only
        used = script == "slot" or state in ("fresh", "behind")
        assert len(run.starts()) == int(used)
        lines = r.stdout.splitlines()
        assert lines.count(NOTE) == (note if used else 0)
        assert f"DONE Repo={DEFAULT}" in lines and "fetched=True" not in r.stdout
        if first and not kw:
            assert lines == first.stdout.splitlines()
    if script == "slot":
        saved = json.loads((run.root / "studio-slot" / "slot.json").read_text(encoding="utf-8"))
        assert saved["slot"] == "slot-9" and "release.git" not in json.dumps(saved)


@needs_ps
@shells
@both
def test_a_repository_given_by_the_caller_is_used_as_it_is(tmp_path, shell, script):
    run = Run(tmp_path, script, shell)
    text = _text(script, NEW[script], SPY)
    for given in ("https://git.example.com/me/fork.git", DEFAULT):
        run.reset()
        r = run.run(text, [LOCAL_ROW, GITHUB_ROW], "-Repo", given)
        assert r.returncode == 0 and f"DONE Repo={given}" in r.stdout, r.stdout + r.stderr
        assert not run.spyfile.exists() and not run.starts()
        assert not [x for x in _cmds(r) if "set-url" in x]
    run.reset()
    r = run.run(text, [LOCAL_ROW, GITHUB_ROW], FOUNDRY_REPO="https://git.example.com/me/fork.git")
    # the workstation's FOUNDRY_REPO; a slot has no such option, so it reads the list
    assert run.spyfile.exists() == (script == "slot"), r.stdout + r.stderr


# ------------------------------------------------------------------ what the block is given

@needs_ps
@shells
@both
def test_how_the_block_is_started(tmp_path, shell, script):
    run = Run(tmp_path, script, shell)
    text = _text(script, NEW[script], SPY)
    # a long list, with text that is not ASCII
    sources = {"sources": [LOCAL_ROW, GITHUB_ROW], "note": "gr\u00fc\u00df \u2713 \U0001f600 " * 9000, "end": "here"}
    mine = {"RELEASE_SIGNERS": "ssh-ed25519 AAAAcaller", "SIGS_FROM": "9.9.9", "SSH_KEYGEN": r"C:\caller\ssh-keygen.exe",
            "FOUNDRY_ALLOW_UNVERIFIED": "1"}
    for unattended in ([False, True] if script == "slot" else [False]):
        run.reset()
        r = run.run(text, sources, unattended=unattended, **mine)
        assert r.returncode == 0, r.stdout + r.stderr
        s = run.spy()
        work = str(run.workdir)
        assert s["argv"] == [VER, work + r"\release.git", "yes"]
        assert run.starts() == [["-3.12", work + r"\release-fetch.py", *s["argv"]]]
        assert json.loads(s["stdin"].encode("latin-1")) == sources       # whole, unchanged, on stdin
        env = s["env"]
        # the script's own constants (none pinned), never the caller's; its temp files in $work
        assert env.get("RELEASE_SIGNERS", "") == env.get("SIGS_FROM", "") == env.get("SSH_KEYGEN", "") == ""
        assert env["TEMP"] == env["TMP"] == env["TMPDIR"] == work and s["cwd"] == work
        assert env.get("FOUNDRY_ALLOW_UNVERIFIED", "") == ("" if unattended else "1")
        assert TOKEN not in json.dumps({k: v for k, v in env.items()})
        url = "file://" + work.replace("\\", "/") + "/release.git"
        assert f"DONE Repo={url}" in r.stdout
        # a fresh checkout's origin is put back, and nothing saved names the folder
        assert f"git -C {run.root}\\app remote set-url origin {DEFAULT}" in _cmds(r)
        if script == "slot":
            assert "release.git" not in (run.root / "studio-slot" / "slot.json").read_text(encoding="utf-8")


@needs_ps
@shells
@both
def test_trusted_only_when_the_certificate_was_pinned_in_this_run(tmp_path, shell, script):
    run = Run(tmp_path, script, shell)
    text = _text(script, NEW[script], SPY)
    https, http_ = "https://127.0.0.1:1", "http://127.0.0.1:1"
    if script == "slot":                                # its helper always writes tls_pinned
        cases = [(PIN, https, [], "yes"), ("", http_, [], "no")]
    else:
        cases = [(None, https, ["-Fingerprint", PIN], "yes"),                    # an older client: no key
                 (None, https, ["-Fingerprint", PIN.replace(":", "").lower()], "yes"),
                 (PIN, https, [], "yes"),
                 (None, http_, [], "no"), (None, http_, ["-Fingerprint", PIN], "no"),
                 (PIN, http_, ["-Fingerprint", PIN], "no"), (PIN, http_, ["-Fingerprint", ""], "no")]
    for pinned, router, args, want in cases:
        run.reset()
        r = run.run(text, [GITHUB_ROW], *args, pinned=pinned, router=router)
        assert r.returncode == 0, r.stdout + r.stderr
        assert run.spy()["argv"][2] == want, (pinned, router, args)


def _api(tmp: Path) -> Path:
    f = tmp / "api.py"
    f.write_text(_here(NEW["workstation"], "Helper").split("@'\n", 1)[1].rsplit("\n'@", 1)[0], encoding="utf-8")
    return f


def _helper(tmp: Path, cmd: str, **env):
    return subprocess.run([sys.executable, str(_api(tmp)), cmd], capture_output=True, text=True, input="",
                          env={**os.environ, "FINGERPRINT": "", "OUT": str(tmp / "o.json"), **env})


def test_the_pinned_step_writes_the_key_an_older_client_leaves_out(tmp_path):
    out = tmp_path / "o.json"
    low = PIN.replace(":", "").lower()
    # (v0.181.379: with no fingerprint the client made the normal check, whatever the file says)
    for had, router, fp, want in (({}, "https://r", PIN, PIN), ({}, "https://r", low, PIN), ({"tls_pinned": low}, "https://r", "", ""),
                                  ({}, "https://r", "", ""), ({"tls_pinned": "junk"}, "https://r", "", ""),
                                  ({"tls_pinned": PIN}, "http://r", "", ""), ({"tls_pinned": PIN}, "http://r", PIN, "")):
        out.write_text(json.dumps({**had, "router": router, "keys": {"a": "b"}}), encoding="utf-8")
        r = _helper(tmp_path, "pinned", ROUTER=router, FINGERPRINT=fp)
        assert r.returncode == 0 and not r.stdout, r.stderr
        assert json.loads(out.read_text(encoding="utf-8")) == {"router": router, "keys": {"a": "b"}, "tls_pinned": want,
                                                               "tls_trusted": router.startswith("https") and not fp}
    # after each read of the enrolment, before anything uses the file
    t = NEW["workstation"]
    assert t.count('Invoke-Helper @("pinned")') == 2
    second = t.index('"--repo-key")')
    assert second < t.index('Invoke-Helper @("pinned")', second) < t.index("workstation apply", second)


@pytest.mark.parametrize("tls", [True, False])
def test_the_workstations_enrolment_names_the_certificate_it_was_read_with(tmp_path, tls):
    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            # over http a forged answer may claim anything
            b = json.dumps({"kind": "workstation", "machine": "m", "project": "p", "router_version": VER,
                            "tls_pinned": PIN, "router": "x"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    pem, sha = cert(tmp_path, "router")
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(pem)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http{'s' if tls else ''}://127.0.0.1:{srv.server_address[1]}"
        r = _helper(tmp_path, "enroll", ROUTER=url, FINGERPRINT=sha if tls else "", CODE="FNDR",
                    FOUNDRY_CLIENT_CONFIG=str(tmp_path / "client.toml"))
        assert r.returncode == 0, r.stdout + r.stderr
        d = json.loads((tmp_path / "o.json").read_text(encoding="utf-8"))
        want = ":".join(sha.upper()[i:i + 2] for i in range(0, 64, 2)) if tls else ""
        assert (d["router"], d["tls_pinned"]) == (url, want)
        if tls:                                          # another certificate: no answer at all
            (tmp_path / "o.json").unlink()
            assert _helper(tmp_path, "enroll", ROUTER=url, FINGERPRINT=PIN, CODE="FNDR").returncode == 1
            assert not (tmp_path / "o.json").exists()
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------ ssh-keygen

def _keyed(script: str, pub: str, sysdir: Path, block=SPY, sigs_from: str = "") -> str:
    """The run with a release key pinned, its ssh-keygen search pointed at a test folder."""
    t = _text(script, NEW[script], block)
    assert t.count(CONSTS) == 1 and t.count(SYSDIR) == 1
    t = t.replace(CONSTS, f'$ReleaseSigners = @("{pub}")\n$SigsFrom = "{sigs_from}"\n$env:ProgramFiles = $null\n')
    return t.replace(SYSDIR, f"'{sysdir}'")


@pytest.fixture()
def openssh(tmp_path):
    """<tmp>/sys, where the script is told to look, and what puts a real OpenSSH folder there: a
    link, taken away again however the test ends (the link only)."""
    sysdir = tmp_path / "sys"
    sysdir.mkdir()

    def put() -> Path:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(sysdir / "OpenSSH"), str(Path(KEYGEN).parent)],
                       check=True, capture_output=True)
        return sysdir / "OpenSSH" / "ssh-keygen.exe"
    yield sysdir, put
    if (sysdir / "OpenSSH").exists():
        os.rmdir(sysdir / "OpenSSH")


@needs_ps
@needs_kg
@shells
@both
def test_ssh_keygen_is_found_by_its_full_path_never_on_path(tmp_path, shell, script, openssh):
    run = Run(tmp_path, script, shell)
    pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMade foundry-release"
    shutil.copy(KEYGEN, run.bin / "ssh-keygen.exe")                  # on PATH: never taken
    # (its libraries stay behind, so one that is taken would not even answer)
    sysdir, put = openssh
    r = run.run(_keyed(script, pub, sysdir, sigs_from="0.1.0"), [GITHUB_ROW])
    assert r.returncode == 0, r.stdout + r.stderr
    env = run.spy()["env"]
    assert env["SSH_KEYGEN"] == str(run.workdir / "no-ssh-keygen.exe")     # not there: the check stops
    assert env["RELEASE_SIGNERS"] == pub and env["SIGS_FROM"] == "0.1.0"
    # one that knows -Y verify, where the script looks
    run.reset()
    found = put()
    r = run.run(_keyed(script, pub, sysdir), [GITHUB_ROW])
    assert r.returncode == 0 and run.spy()["env"]["SSH_KEYGEN"] == str(found), r.stdout + r.stderr
    # no key pinned: it is not even looked for
    run.reset()
    t = _text(script, NEW[script], SPY).replace(COMMON, COMMON + "function Find-SshKeygen { Rec 'looked for'; return 'x' }\n")
    r = run.run(t, [GITHUB_ROW])
    assert r.returncode == 0 and "looked for" not in r.stdout


# ------------------------------------------------------------------ how it stops

@needs_ps
@shells
@both
def test_every_stop_names_its_reason_last_and_changes_nothing(tmp_path, shell, script):
    run = Run(tmp_path, script, shell)
    text = _text(script, NEW[script], SPY)
    why = "the release sources name different commits for v0.1.2: GitHub aa, the LAN copy bb"
    said = {"T_OUT": "   ! GitHub did not give v0.1.2: caf\u00e9\n", "T_ERR": f"\n\u2717 {why}: stopped, nothing changed\n"}
    crash = {"T_OUT": "", "T_ERR": 'Traceback (most recent call last):\n  File "x"\nValueError: boom\n'}
    for rc in (1, 2, 12):
        for unattended in ([False, True] if script == "slot" else [False]):
            for app in (False, True):
                run.reset(app=app)
                if not app and script == "workstation":
                    assert not run.root.exists()
                env = STATES["running"] if app and script == "slot" else STATES["behind"] if app else {}
                r = run.run(text, [LOCAL_ROW, GITHUB_ROW], unattended=unattended, **env, **said, T_RC=str(rc))
                want = 12 if rc == 12 and unattended else 1            # 12: the slot's upgrade tries again
                assert r.returncode == want, r.stdout + r.stderr
                lines = [x for x in r.stdout.splitlines() if x.strip()]
                assert lines[-1] == "STUB finally"
                assert lines[-2] == ("X " if want == 12 else "DIE: ") + why + ": stopped, nothing changed"
                assert "WARN: GitHub did not give v0.1.2: caf?" in lines
                assert ("WARN: Nothing else changed (the enrolment stays)." in lines) == (script == "slot")
                # nothing cloned, fetched, locked, stopped or written
                assert not [x for x in _stubs(r.stdout) if re.match(r"lock|stop|bash|py |git .*(clone|fetch|checkout)", x)]
                if script == "slot":
                    assert not (run.root / "studio-slot" / "slot.json").exists()
                    assert not (run.root / "specs.json").exists()
                elif not app:
                    assert not run.root.exists()
    run.reset()
    r = run.run(text, [GITHUB_ROW], **crash, T_RC="1")
    assert r.returncode == 1 and ("DIE: Foundry v0.1.2 could not be read from the router's release sources (exit 1) "
                                  "ValueError: boom: stopped, nothing changed") in r.stdout, r.stdout


@needs_ps
@shells
def test_no_python_or_no_release_number_stops_before_the_block(tmp_path, shell):
    fns = HEAD + _fn(NEW["slot"], "Format-Shown") + _here(NEW["slot"], "ReleaseFetch") + CONSTS + _fetch_fns()
    call = "$work = $env:T_WORK\n[Console]::Out.WriteLine('GOT ' + (Read-ReleaseSources $env:RV '' $false))\n"
    system = r"C:\Windows\System32;C:\Windows"
    r = _run_args(shell, tmp_path, fns + call, [], {"T_WORK": str(tmp_path), "RV": VER, "PATH": system})
    assert r.returncode == 1 and _last(r) == "DIE: py (Python 3.12) was not found: stopped, nothing fetched", r.stdout
    for junk in ('0.1.2" yes', "0.1.2\n", "v0.1.2", "", "0.1", "0.1.2-rc1"):
        r = _run_args(shell, tmp_path, fns + call, [], {"T_WORK": str(tmp_path), "RV": junk})
        assert r.returncode == 1 and "is not a release number (n.n.n)" in _last(r), junk
    assert not (tmp_path / "release-fetch.py").exists()


# ------------------------------------------------------------------ for real

class World:
    """GitHub (http) and the LAN copy (https, sign-in needed) with v0.1.0 to v0.1.2 of one
    repository; git and the block are the real ones."""

    def __init__(self, tmp: Path):
        self.repo = tmp / "origin"
        self.repo.mkdir()
        g(self.repo, "init", "-q", "-b", "main")
        commit(self.repo, {"kept.py": "a\n"}, "base")
        for v in ("0.1.0", "0.1.1", VER):
            self.commit = release(self.repo, v)
        self.pem, self.pin = cert(tmp, "lan")
        self.gh, self.lan = Web(tmp / "ghroot"), Web(tmp / "lanroot", self.pem, need=BASIC)
        publish(self.repo, self.gh, GH_REPO)
        publish(self.repo, self.lan, LAN_REPO)
        self.local = {**LOCAL_ROW, "git_url": f"{self.lan.url}/{LAN_REPO}.git", "cert_sha256": self.pin}
        line = 'GITHUB = "https://github.com"\n'
        assert BLOCK.count(line) == 1
        self.block = BLOCK.replace(line, f'GITHUB = "{self.gh.url}"\n')


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.gh.stop()
    w.lan.stop()


def _checkout(run: Run, w: World) -> None:
    app = run.root / "app"
    assert g(app, "rev-parse", "HEAD") == g(app, "rev-parse", f"v{VER}^{{commit}}") == w.commit
    assert g(app, "status", "--porcelain") == "" and (app / "kept.py").is_file()
    g(app, "fsck")
    # files of its own (no link into the private folder, whose permissions they would keep)
    assert all(p.stat().st_nlink == 1 for p in (app / ".git" / "objects").rglob("*") if p.is_file())
    for f in (app / ".git" / "config", run.root / "studio-slot" / "slot.json"):
        if f.exists():
            assert "release.git" not in f.read_text(encoding="utf-8") and "file://" not in f.read_text(encoding="utf-8")


@needs_ps
@shells
@both
def test_both_sources_for_real_a_fresh_machine(tmp_path, shell, script, world):
    # a private folder with spaces, %41, #, ' and a letter that is not ASCII in its name
    run = Run(tmp_path, script, shell, work="w o%41 #'\u00e9")
    r = run.run(_text(script, NEW[script], world.block), [world.local, GITHUB_ROW], T_REAL="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"OK: Foundry v{VER} read from the LAN copy ({world.lan.url}) and GitHub: the same commit" in r.stdout
    _checkout(run, world)
    assert g(run.root / "app", "remote", "get-url", "origin") == DEFAULT
    cmds = _cmds(r)
    assert not [x for x in cmds if "http" in x and "set-url" not in x] and len(run.starts()) == 1
    # each source was asked once, the LAN one with the read account
    assert len([p for p, _h in world.gh.seen if p.endswith("/info/refs")]) == 1
    assert [h.get("Authorization") for p, h in world.lan.seen if p.endswith("/info/refs")][-1] == BASIC
    if script == "slot":
        # the spec check's copy came from the same folder, shallow as before
        assert len([x for x in cmds if " clone " in x and "file://" in x]) == 2
        assert [x for x in _stubs(r.stdout) if x.startswith("py -3.12 -P -m foundry_client.slot_specs") and x.endswith("copy=True")]
        assert "STUB lock fetched=True" in r.stdout


@needs_ps
@shells
@both
def test_both_sources_for_real_an_older_checkout_moves(tmp_path, shell, script, world):
    run = Run(tmp_path, script, shell)
    run.reset(app=True)
    app = run.root / "app"
    subprocess.run(["cmd", "/c", "rmdir", "/s", "/q", str(app)], check=True)
    subprocess.run([REALGIT, "clone", "-q", "--no-hardlinks", "--branch", "v0.1.1", "-c", "advice.detachedHead=false",
                    str(world.repo), str(app)], check=True)
    for t in ("v0.1.2",):                               # what that older checkout does not have yet
        g(app, "tag", "-d", t)
    g(app, "remote", "set-url", "origin", "https://example.com/kept.git")
    r = run.run(_text(script, NEW[script], world.block), [GITHUB_ROW, world.local], T_REAL="1",
                T_RUNNING="1" if script == "slot" else "")
    assert r.returncode == 0, r.stdout + r.stderr
    _checkout(run, world)
    assert g(app, "remote", "get-url", "origin") == "https://example.com/kept.git"      # as it was
    assert not [x for x in _cmds(r) if "set-url" in x]
    if script == "slot":                                # read before the lock and the stops
        assert "STUB lock fetched=True" in r.stdout and "STUB stop-signin S-lanes fetched=True" in r.stdout


@needs_ps
@shells
@both
def test_the_real_stops(tmp_path, shell, script, world):
    run = Run(tmp_path, script, shell)
    text = _text(script, NEW[script], world.block)

    def stops(rows, want, *, code=1, **kw):
        run.reset()
        r = run.run(text, rows, T_REAL="1", **kw)
        assert r.returncode == code, r.stdout + r.stderr
        last = [x for x in r.stdout.splitlines() if x.strip()][-2]
        assert re.match(r"(DIE:|X) ", last) and want in last, r.stdout
        assert not _cmds(r) and not (run.root / "app").exists()
        assert not (run.root / "studio-slot" / "slot.json").exists()

    rows = [world.local, GITHUB_ROW]
    un = {"unattended": True} if script == "slot" else {}
    late = 12 if un else 1
    # another certificate than the pinned one: no fallback to GitHub
    _pem, other = cert(tmp_path, "other")
    stops([{**world.local, "cert_sha256": other}, GITHUB_ROW], "is not the pinned one", **un)
    # no source answers, then the LAN copy alone (no release key is pinned)
    world.gh.fail = 503
    stops(rows, "it counts alone only with a signature by the release key", code=late, **un)
    world.lan.fail = 503
    stops(rows, f"cannot download Foundry v{VER} from any source", code=late, **un)
    stops(rows, f"cannot download Foundry v{VER} from any source")                       # by hand
    world.gh.fail = world.lan.fail = 0
    # different commits
    g(world.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "moved")
    g(world.repo, "tag", "-f", f"v{VER}")
    publish(world.repo, world.lan, LAN_REPO)
    stops(rows, f"the release sources name different commits for v{VER}", **un)


@needs_ps
@needs_kg
@shells
@both
def test_the_lan_copy_alone_with_the_release_keys_signature(tmp_path, shell, script, world, openssh):
    run = Run(tmp_path, script, shell)
    k = Keys(tmp_path)
    world.gh.fail = 503
    sums = (f"{'a' * 64}  install/slot.ps1\n@release  {VER}\n@file  SHA256SUMS\n@commit  {world.commit}\n").encode()
    k.sign(sums, tmp_path / "sig")
    at = f"/{LAN_REPO}/releases/download/v{VER}/SHA256SUMS"
    world.lan.files.update({at: (200, sums), at + ".sig": (200, (tmp_path / "sig").read_bytes())})
    sysdir, put = openssh
    text = _keyed(script, k.pub, sysdir, world.block, "0.1.0")
    # no ssh-keygen where the script looks: stopped, though one is on PATH
    path = f"{run.bin};{Path(KEYGEN).parent};{os.environ['PATH']}"
    r = run.run(text, [world.local, GITHUB_ROW], T_REAL="1", PATH=path)
    assert r.returncode == 1 and "no ssh-keygen with -Y verify here: stopped, nothing changed" in r.stdout, r.stdout
    put()
    run.reset()
    r = run.run(text, [world.local, GITHUB_ROW], T_REAL="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"OK: Foundry v{VER} read from the LAN copy ({world.lan.url}), signed by the release key" in r.stdout
    _checkout(run, world)
    world.lan.files[at] = (200, sums + b"\n")                        # changed after it was signed
    run.reset()
    r = run.run(text, [world.local, GITHUB_ROW], T_REAL="1")
    assert r.returncode == 1 and "is not signed by the release key: stopped, nothing changed" in r.stdout, r.stdout
