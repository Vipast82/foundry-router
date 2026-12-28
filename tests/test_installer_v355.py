"""v0.181.355 (slot upgrade): the Windows slot installer's -Unattended (contract U3).

With -Unattended (only with -Repair) every question stops the run with "... needs an answer: run
install\\slot.ps1 -Repair by hand": the router's address, a code, the router's certificate (the
helper exits 11, the installer stops naming it). The router's own copy of the installer gets the
switch too ($Matched passes every option on). slot-upgrade.ps1 goes to C:\\Foundry\\bin with the
other scripts, and a run that goes to the end exits 0.

The installer never runs here: its param block, functions and blocks are cut from its text and
run with -File under both PowerShells with stand-ins for Read-Host, the helper and the downloads
(tests/test_installer_d62b_v354.py's harness); the helper (api.py) runs as a script with a
stand-in TLS connection."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_installer_d62b_v354 import (HEAD, PS1, SHELLS, _block, _fn, _helper, _run_ps,
                                            _stubs, needs_ps)

ROOT = Path(__file__).resolve().parents[1]
WIN_DIR = ROOT / "contrib" / "studio-slot" / "windows"


def _params() -> str:
    a = PS1.index("[CmdletBinding()]\nparam(")
    return PS1[a:PS1.index("\n)\n", a) + 3]


def _run_args(shell, tmp_path, text, args, env=None, name="t.ps1"):
    f = tmp_path / name
    f.write_text(text, encoding="utf-8")
    return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(f),
                           *args], capture_output=True, text=True, timeout=180, cwd=str(tmp_path),
                          env={**os.environ, **(env or {})})


# v0.181.356 (sums): the downloads stand-in serves the release's SHA256SUMS from the file named by
# SUMS (none named: it cannot be read), and Get-FileHash is the real one for the check's
# -LiteralPath call (the hand-off's own "is it this file" call keeps its stand-in)
SUMS_STUBS = (
    "function Invoke-WebRequest { param([switch]$UseBasicParsing, [string]$OutFile, [int]$TimeoutSec, [Parameter(Position = 0)][string]$Uri)\n"
    "    Rec \"fetch $Uri\"\n"
    "    if ($env:FETCH_FAIL) { throw $env:FETCH_FAIL }\n"
    "    if ($Uri -like '*/SHA256SUMS') { if (-not $env:SUMS) { throw '404 Not Found' }\n"
    "        return [pscustomobject]@{ Content = [IO.File]::ReadAllText($env:SUMS) } }\n")
HASH_STUB = ("function Get-FileHash { param([string]$Path, [string]$LiteralPath, [string]$Algorithm)\n"
             "    if ($LiteralPath) { return Microsoft.PowerShell.Utility\\Get-FileHash -Algorithm $Algorithm -LiteralPath $LiteralPath }\n"
             "    [pscustomobject]@{ Hash = $Path } }\n")


def _served_sums(tmp_path, new: str, slot: bool = True) -> str:
    """v0.181.356 (sums): a SHA256SUMS with the real lines of the copy the stand-in writes ($env:NEW
    as UTF-8; without it, as a release before v0.181.356) and of the empty pins.env it writes
    beside it; its path, for SUMS."""
    import hashlib
    f = tmp_path / "SHA256SUMS"
    line = f"{hashlib.sha256(new.encode('utf-8')).hexdigest()}  install/slot.ps1\n" if slot else ""
    f.write_text(f"{'a' * 64}  install/workstation.ps1\n" + line
                 + f"{hashlib.sha256(b'').hexdigest()}  install/pins.env\n", encoding="utf-8", newline="")
    return str(f)


def _last(r):
    lines = [x for x in r.stdout.splitlines() if x.strip()]
    return lines[-1] if lines else ""


# ------------------------------------------------------------------ the switch

def test_unattended_is_a_switch_refused_without_repair_before_anything_changes():
    p = _params()
    assert "[switch]$Unattended" in p
    refuse = ('if ($Unattended -and -not $Repair) { Die "-Unattended is only for -Repair (a run without it '
              'may ask for a code): run install\\slot.ps1 -Repair -Unattended" }')
    assert PS1.count(refuse) == 1
    # right after the administrator check, before the accounts, the tools or C:\Foundry
    at = PS1.index(refuse)
    assert PS1.index('if (-not $admin) { Die "run this as an administrator') < at
    assert at < PS1.index("if ($StudioUser) { $studio = Get-StudioAccount $StudioUser }")
    assert at < PS1.index('Say "1/8 tools"') < PS1.index("$rootFound = Test-Path -LiteralPath $Root")


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_unattended_without_repair_stops_the_run(tmp_path, shell):
    refuse = _block("# v0.181.355 (slot upgrade): an unattended run only repairs",
                    'Write-Host "`nFoundry Studio slot installer')
    text = _params() + "\n" + HEAD + refuse + "[Console]::Out.WriteLine('GO ON')\n"
    r = _run_args(shell, tmp_path, text, ["-Unattended"])
    assert r.returncode == 1 and _last(r) == ("DIE: -Unattended is only for -Repair (a run without it may "
                                              "ask for a code): run install\\slot.ps1 -Repair -Unattended"), r.stdout + r.stderr
    for args in (["-Unattended", "-Repair"], ["-Repair"], []):
        r = _run_args(shell, tmp_path, text, args)
        assert r.returncode == 0 and _last(r) == "GO ON", (args, r.stdout + r.stderr)


# ------------------------------------------------------------------ every question stops it

READHOST = ("function Read-Host { param([string]$Prompt, [switch]$AsSecureString)\n"
            "    Rec \"asked $Prompt\"\n"
            "    $s = New-Object Security.SecureString; foreach ($c in 'FNDR-AAAA-BBBB-CCCC'.ToCharArray()) { $s.AppendChar($c) }\n"
            "    if ($AsSecureString) { return $s }; return 'http://10.0.0.9:11435' }\n")


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_routers_address_is_never_asked_unattended(tmp_path, shell):
    body = (HEAD + _fn("Get-RouterFromClient") + READHOST +
            f"$cfgDir = '{tmp_path}'\n$Unattended = [bool]$env:UNATT\n"
            "[Console]::Out.WriteLine('ROUTER ' + (Get-RouterFromClient))\n")
    r = _run_ps(shell, tmp_path, body, {"UNATT": "1"})
    assert r.returncode == 1 and _last(r) == (
        "DIE: the router's address (no -Router, and neither slot.json nor client.toml names it) needs "
        "an answer: run install\\slot.ps1 -Repair by hand"), r.stdout + r.stderr
    assert not [x for x in _stubs(r.stdout) if x.startswith("asked")]
    # this account's client.toml names it: nothing asked, nothing stopped
    (tmp_path / "client.toml").write_text('backend_url = "http://10.0.0.5:11435"\n', encoding="utf-8")
    r = _run_ps(shell, tmp_path, body, {"UNATT": "1"})
    assert r.returncode == 0 and _last(r) == "ROUTER http://10.0.0.5:11435", r.stdout + r.stderr
    # attended: asked, as before
    (tmp_path / "client.toml").unlink()
    r = _run_ps(shell, tmp_path, body, {"UNATT": ""})
    assert _last(r) == "ROUTER http://10.0.0.9:11435" and "STUB asked Foundry router address" in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_code_is_never_asked_unattended(tmp_path, shell):
    body = (HEAD + _fn("Read-SecretCode") + READHOST + "$Unattended = [bool]$env:UNATT\n"
            "[Console]::Out.WriteLine('CODE ' + (Read-SecretCode 'One-time code from Access -> Machines (FNDR-XXXX-XXXX-XXXX)'))\n")
    r = _run_ps(shell, tmp_path, body, {"UNATT": "1"})
    assert r.returncode == 1 and _last(r) == (
        "DIE: the question 'One-time code from Access -> Machines (FNDR-XXXX-XXXX-XXXX)' needs an answer: "
        "run install\\slot.ps1 -Repair by hand"), r.stdout + r.stderr
    assert not [x for x in _stubs(r.stdout) if x.startswith("asked")]
    r = _run_ps(shell, tmp_path, body, {"UNATT": ""})
    assert _last(r) == "CODE FNDR-AAAA-BBBB-CCCC" and "STUB asked One-time code" in r.stdout


def test_every_read_host_is_guarded():
    """Every Read-Host of the installer sits in a function that stops an unattended run first."""
    n = 0
    for m in re.finditer(r"Read-Host ", PS1):
        n += 1
        fn = PS1.rindex("\nfunction ", 0, m.start())
        guard = PS1[fn:m.start()]
        assert "if ($Unattended) { Die " in guard and "needs an answer: run install\\slot.ps1 -Repair by hand" in guard
    assert n == 2
    # the helper's own question (the certificate): stopped by UNATTENDED (exit 11) before it
    helper = re.search(r"\$Helper = @'\n(.*?)\n'@\n", PS1, re.S).group(1)
    assert helper.index('os.environ.get("UNATTENDED") == "1"') < helper.index("sys.stdin.readline()")
    assert helper.count("sys.stdin") == 1


def _tls_run(tmp_path, api, cmd="repair"):
    run = tmp_path / "run.py"
    run.write_text(
        "import http.client, json, runpy, ssl, sys\n"
        "REQS = sys.argv[1]\n"
        "class Sock:\n"
        "    def getpeercert(self, binary_form=False): return b'cert-bytes'\n"
        "class Resp:\n"
        "    status = 200\n"
        "    def read(self): return json.dumps({'kind': 'slot', 'machine': 'm1', 'project': 'p', 'slot': 's1',\n"
        "                                       'router_version': '0.181.355', 'key': 'K' * 30}).encode()\n"
        "class Conn:\n"
        "    def __init__(self, *a, **k): self.sock, self.ctx = Sock(), k['context']\n"
        "    def close(self): pass\n"
        "    def connect(self):\n"                    # a self-signed certificate (v0.181.379)
        "        if self.ctx.check_hostname:\n"
        "            e = ssl.SSLCertVerificationError(1, 'x'); e.verify_message = 'self-signed'; raise e\n"
        "    def request(self, *a, **k): open(REQS, 'a').write('request\\n')\n"
        "    def getresponse(self): return Resp()\n"
        "http.client.HTTPSConnection = Conn\n"
        f"sys.argv = [{str(api)!r}, {cmd!r}]\n"
        f"runpy.run_path({str(api)!r}, run_name='__main__')\n", encoding="utf-8")
    return run


@pytest.mark.parametrize("cmd", ["repair", "enroll"])
def test_the_certificate_question_stops_an_unattended_run_with_exit_11(tmp_path, cmd):
    api = _helper(tmp_path)
    run = _tls_run(tmp_path, api, cmd)
    (tmp_path / "key.txt").write_text("fnd_testkey355_value_000001", encoding="utf-8")
    reqs = tmp_path / "requests.txt"
    env = {**os.environ, "ROUTER": "https://127.0.0.1:9", "FINGERPRINT": "", "CODE": "FNDR-AAAA-BBBB-CCCC",
           "KEYFILE": str(tmp_path / "key.txt"), "OUT": str(tmp_path / "enroll.json"),
           "PYTHONIOENCODING": "utf-8", "UNATTENDED": "1"}
    # a "y" waiting on standard input is never read
    r = subprocess.run([sys.executable, "-I", str(run), str(reqs)], input="y\n", capture_output=True, text=True,
                       timeout=60, env=env, cwd=str(tmp_path))
    assert r.returncode == 11, r.stdout + r.stderr
    assert "X the router's certificate (SHA-256 " in r.stderr and "needs an answer" in r.stderr
    assert "[y/N]" not in r.stderr and not r.stdout
    assert not reqs.exists() and not (tmp_path / "enroll.json").exists()
    # a fingerprint given (slot.json's): no question, the call goes on
    import hashlib
    fp = hashlib.sha256(b"cert-bytes").hexdigest().upper()
    env["FINGERPRINT"] = ":".join(fp[i:i + 2] for i in range(0, len(fp), 2))
    r = subprocess.run([sys.executable, "-I", str(run), str(reqs)], capture_output=True, text=True, timeout=60, env=env,
                       cwd=str(tmp_path))
    assert r.returncode == 0 and reqs.exists(), r.stdout + r.stderr
    # attended: the question, as before
    env["FINGERPRINT"], env["UNATTENDED"] = "", ""
    r = subprocess.run([sys.executable, "-I", str(run), str(reqs)], input="n\n", capture_output=True, text=True,
                       timeout=60, env=env, cwd=str(tmp_path))
    assert r.returncode != 0 and "[y/N]" in r.stderr and "certificate not confirmed" in r.stderr


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_helper_is_told_and_the_repair_stops_on_exit_11(tmp_path, shell):
    py = ("function py {\n"
          "    Rec (\"py \" + ($args -join ' ') + \" unattended=\" + $env:UNATTENDED)\n"
          "    $global:LASTEXITCODE = [int]$env:PY_RC\n"
          "}\n")
    blk = _block("    # ------------------------------------------------------------------------------ 2. enroll",
                 '    $slot = [string](Invoke-Helper @("get", "slot"))')
    key = tmp_path / "slot-key.txt"
    key.write_text("x", encoding="utf-8")
    body = (HEAD + py + _fn("Invoke-Helper") +
            f"$api = 'api.py'; $answer = 'enroll.json'; $Router = 'https://10.0.0.2:11436'; $Fingerprint = ''\n"
            f"$keyFile = '{key}'; $Repair = $true; $enrolled = $true; $CodeFile = ''\n"
            "$Unattended = [bool]$env:UNATT\n" + blk +
            "[Console]::Out.WriteLine('GO ON unattended-left=' + [string]$env:UNATTENDED)\n")
    r = _run_ps(shell, tmp_path, body, {"UNATT": "1", "PY_RC": "11"})
    assert r.returncode == 1 and _last(r) == (
        "DIE: the router's certificate (no -Fingerprint, and slot.json names none) needs an answer: run "
        "install\\slot.ps1 -Repair by hand"), r.stdout + r.stderr
    assert _stubs(r.stdout) == ["py -3.12 api.py repair unattended=1"]
    r = _run_ps(shell, tmp_path, body, {"UNATT": "", "PY_RC": "0"})
    assert r.returncode == 0 and _last(r) == "GO ON unattended-left=", r.stdout + r.stderr
    assert _stubs(r.stdout) == ["py -3.12 api.py repair unattended="]
    r = _run_ps(shell, tmp_path, body, {"UNATT": "1", "PY_RC": "1"})
    assert r.returncode == 1 and _last(r) == "DIE: could not read this slot's enrolment from the router"
    # the enrolment with a code names it too (never with -Repair; for a run whose code is in a file)
    assert ('if ($rc -eq 11) { Die "the router\'s certificate (no -Fingerprint) needs an answer: run '
            'install\\slot.ps1 -Repair by hand" }') in PS1


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_routers_own_copy_gets_unattended_too(tmp_path, shell):
    """$Matched: the router's copy of the installer runs with every option this run got."""
    blk = _block("    if (-not $Matched) {", "    # ------------------------------------------------------------------------------ 2. enroll")
    new = ("param([string]$Router, [switch]$Repair, [switch]$Unattended, [switch]$Matched, [string]$LanesUser, [string]$Root)\n"
           "[IO.File]::WriteAllText($env:GOT, ((@($PSBoundParameters.Keys | Sort-Object) -join ',') + ' ' + $Router))\n"
           "exit 7\n")
    # v0.181.356 (sums): a router at v0.181.356, whose SHA256SUMS has the copy's line (an unattended
    # run never runs a copy with no published sum)
    stubs = ("function Invoke-Helper([string[]]$HelperArgs) { $global:LASTEXITCODE = 0; return '0.181.356' }\n"
             + SUMS_STUBS +
             "    if ($Uri -like '*/install/slot.ps1') { [IO.File]::WriteAllText($OutFile, $env:NEW) } else { [IO.File]::WriteAllText($OutFile, '') } }\n"
             + HASH_STUB +
             f"$work = '{tmp_path}'\n$Router = 'http://10.0.0.2:11435'\n")
    # v0.181.356 (sums): the hand-off checks the copy with these functions
    sums = _block("# v0.181.356 (sums): the router's copy of this installer", "# The pins: install\\pins.env")
    text = _params() + "\n" + HEAD + _fn("Format-Shown") + sums + stubs + blk + "[Console]::Out.WriteLine('NOT RUN')\n"
    got = tmp_path / "got.txt"
    # v0.181.355 (fix F12): a root whose scripts are older than the router's (no bin\.release here)
    r = _run_args(shell, tmp_path, text, ["-Repair", "-Unattended", "-LanesUser", "slotlanes", "-Root", str(tmp_path)],
                  {"GOT": str(got), "NEW": new, "SUMS": _served_sums(tmp_path, new), "FETCH_FAIL": ""})
    assert r.returncode == 7, r.stdout + r.stderr
    assert "OK: v0.181.356's install/slot.ps1 matches its published SHA-256" in r.stdout
    assert "NOT RUN" not in r.stdout
    assert got.read_text(encoding="utf-8") == "LanesUser,Matched,Repair,Root,Router,Unattended http://10.0.0.2:11435"
    assert "STUB fetch https://raw.githubusercontent.com/Vipast82/foundry-router/v0.181.356/install/slot.ps1" in r.stdout


# ------------------------------------------------------------------ slot-upgrade.ps1 and the exit

def test_slot_upgrade_goes_to_bin_with_the_other_scripts():
    assert (WIN_DIR / "slot-upgrade.ps1").is_file()
    copy = ('Copy-Item -Force (Join-Path $app "contrib\\studio-slot\\windows\\slot-upgrade.ps1") '
            '(Join-Path $bin "slot-upgrade.ps1")')
    assert PS1.count(copy) == 1
    ok = ('Ok "slot.env ($project) and $bin\\slot-proc, studio-mcp-official, robloxstudio-mcp, slot-checkout, '
          'studio-reopen, foundry-slot, slot-secrets, studio-reset.ps1, account-setup.ps1, account-check.ps1, '
          'slot-upgrade.ps1 (their release goes in .release when this run ends)"')
    assert PS1.count(ok) == 1
    # with the other scripts: after the old release mark goes, before the Ok line and the secrets
    assert PS1.index("Remove-Item -LiteralPath $releaseFile -Force -ErrorAction Stop") < PS1.index(copy) \
        < PS1.index(ok) < PS1.index('Say "6/8 secrets"')


def test_a_run_that_goes_to_the_end_exits_0():
    lines = [x for x in PS1.rstrip().splitlines() if x.strip()]
    assert lines[-1] == "exit 0"
    # after the run's finally (the slot lock let go, the work folder removed) and its last words
    end = PS1.rindex("exit 0")
    assert PS1.rindex("    Exit-SlotLock\n}") < PS1.rindex("make a new code on Access -> Machines and run this again") < end
    # a stop is still exit 1 (Die), and the router's copy's code is passed on
    assert 'function Die([string]$t) { Write-Host "`nX $t" -ForegroundColor Red; exit 1 }' in PS1
    # v0.181.355 (fix round 2): in its own try; an error that ends it is exit 1 (named)
    assert "& $new @params\n                    $newRc = $LASTEXITCODE" in PS1
    assert "                exit $newRc\n" in PS1


def test_the_installer_names_unattended_in_its_help():
    help_ = PS1[:PS1.index("#>")]
    assert "-Unattended (v0.181.355, slot upgrade; only with -Repair)" in help_
    assert "slot-upgrade.ps1" in help_
