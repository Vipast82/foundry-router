"""v0.181.356 (sums), contract S2: install/slot.ps1 checks the router's copy of itself, and the
pins.env that comes with it, against the release's SHA256SUMS before the copy runs (B11's rule,
as workstation.ps1's Test-PublishedHash / Test-PublishedPins), with S2's differences: a line
matches by its full repo path; install/slot.ps1 is published from v0.181.356 on ($SlotSumsFrom),
so from there a missing line or no SHA256SUMS read stops; FOUNDRY_SETUP_SHA256 and
FOUNDRY_ALLOW_UNVERIFIED are ignored under -Unattended; the check sits outside the fetch's try.

The installer never runs here: its param block, the sums functions and the router's-copy hand-off
block are cut from its text and run with -File under both PowerShells, with Invoke-WebRequest
replaced to serve a stand-in slot.ps1, pins.env and SHA256SUMS (or fail); Get-FileHash is the
real one (tests/test_installer_fix355_v355.py's harness)."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_installer_d62b_v354 import HEAD, PS1, SHELLS, _block, _fn, _stubs, needs_ps
from tests.test_installer_v355 import _last, _params, _run_args

ROOT = Path(__file__).resolve().parents[1]
HAND = "    # ------------------------------------------------------------------------------ 2. enroll"
SUMS_URL = "https://github.com/Vipast82/foundry-router/releases/download/v{rv}/SHA256SUMS"
CANNOT = ("cannot read v{rv}'s SHA256SUMS to check its {path}: stopped, nothing changed. Try again in a few "
          "minutes (a release's files appear a few minutes after its tag), pin the installer's hash with "
          "FOUNDRY_SETUP_SHA256=<hex>, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
# read, with no line for the file (by hand; unattended names neither way past it)
NOLINE = ("v{rv}'s SHA256SUMS has no line for {path}: stopped, nothing changed. Pin the installer's hash "
          "with FOUNDRY_SETUP_SHA256=<hex>, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
NOLINE_U = ("v{rv}'s SHA256SUMS has no line for {path}: stopped, nothing changed (an unattended run never "
            "runs an unchecked installer: run install\\slot.ps1 -Repair by hand)")
# v0.181.356 (fix F2): unattended and SHA256SUMS not read: exit 12, Die's line, no pin or unverified named
UNREAD = ("X v{rv}'s SHA256SUMS could not be read yet (a release's files appear a few minutes after its tag): "
          "the slot's upgrade tries again later, or run install\\slot.ps1 -Repair by hand")

# the router's copy: says it ran, and whether a pins.env lies beside it (it reads that one)
NEW = ("param([string]$Router, [switch]$Repair, [switch]$Unattended, [switch]$Matched, [string]$LanesUser, [string]$Root)\r\n"
       "[Console]::Out.WriteLine('ROUTERS COPY RAN pins=' + [string](Test-Path -LiteralPath (Join-Path $PSScriptRoot 'pins.env')))\r\n"
       "exit 7\r\n").encode()
PINS = b"NODE_VERSION=22.21.0\nPYTHON_WINDOWS_VERSION=3.12.10\n"
GOOD_SLOT = hashlib.sha256(NEW).hexdigest()
GOOD_PINS = hashlib.sha256(PINS).hexdigest()

STUBS = r"""
function Invoke-Helper([string[]]$HelperArgs) { $global:LASTEXITCODE = 0; return $env:RV }
function Invoke-WebRequest {
    param([switch]$UseBasicParsing, [string]$OutFile, [int]$TimeoutSec, [Parameter(Position = 0)][string]$Uri)
    Rec "fetch $Uri timeout=$TimeoutSec"
    if ($Uri -like '*/SHA256SUMS') {
        if ($env:SUMS_FAIL) { throw $env:SUMS_FAIL }
        $b = [IO.File]::ReadAllBytes($env:SUMS)
        # pwsh gives an octet-stream answer as bytes, Windows PowerShell 5.1 as text
        if ($env:SUMS_AS -eq 'text') { return [pscustomobject]@{ Content = [Text.Encoding]::ASCII.GetString($b) } }
        return [pscustomobject]@{ Content = $b }
    }
    if ($Uri -like '*/install/slot.ps1') {
        if ($env:SAME) { Copy-Item -LiteralPath $PSCommandPath -Destination $OutFile } else { Copy-Item -LiteralPath $env:NEW -Destination $OutFile }
        return
    }
    if ($Uri -like '*/install/pins.env') {
        if ($env:PINS_FAIL) { [IO.File]::WriteAllText($OutFile, 'NODE_VERS'); throw $env:PINS_FAIL }
        Copy-Item -LiteralPath $env:PINS -Destination $OutFile
        return
    }
    throw "unexpected fetch $Uri"
}
"""


def _sums_block() -> str:
    return _block("# v0.181.356 (sums): the router's copy of this installer", "# The pins: install\\pins.env")


def _text(work: Path) -> str:
    blk = _block("    if (-not $Matched) {", HAND)
    return (_params() + "\n" + HEAD + _fn("Format-Shown") + _sums_block() + STUBS
            + f"$work = '{work}'\n$Router = 'http://10.0.0.2:11435'\n" + blk
            + "[Console]::Out.WriteLine('THIS ONE GOES ON')\n")


class Slot:
    """A temp slot root, the router's files (slot.ps1, pins.env, SHA256SUMS) and the run."""

    def __init__(self, tmp_path: Path, shell: str):
        self.tmp, self.shell = tmp_path, shell
        self.root = tmp_path / "Foundry"
        (self.root / "bin").mkdir(parents=True)
        self.work = tmp_path / "work"
        self.work.mkdir()
        src = tmp_path / "src"
        src.mkdir()
        self.new, self.pins, self.sums = src / "slot.ps1", src / "pins.env", src / "SHA256SUMS"
        self.new.write_bytes(NEW)
        self.pins.write_bytes(PINS)
        self.set_sums(f"{'a' * 64}  install/workstation.ps1\n{GOOD_PINS}  install/pins.env\n"
                      f"{'b' * 64}  contrib/studio-slot/proxmox/setup-host.sh\n{GOOD_SLOT}  install/slot.ps1\n")
        self.text = _text(self.work)

    def set_sums(self, text: str):
        self.sums.write_bytes(text.encode())

    def run(self, rv="0.181.356", unattended=False, **env):
        args = ["-Repair", "-LanesUser", "slotlanes", "-Root", str(self.root)] + (["-Unattended"] if unattended else [])
        base = {"RV": rv, "NEW": str(self.new), "PINS": str(self.pins), "SUMS": str(self.sums),
                "FOUNDRY_SETUP_SHA256": "", "FOUNDRY_ALLOW_UNVERIFIED": "", "SUMS_FAIL": "", "PINS_FAIL": "",
                "SAME": "", "SUMS_AS": ""}
        for f in ("slot.ps1", "pins.env"):
            (self.work / f).unlink(missing_ok=True)
        return _run_args(self.shell, self.tmp, self.text, args, {**base, **env})


def _ran(r, pins: bool):
    assert r.returncode == 7, r.stdout + r.stderr
    assert f"ROUTERS COPY RAN pins={pins}" in r.stdout, r.stdout + r.stderr
    assert "THIS ONE GOES ON" not in r.stdout and "DIE:" not in r.stdout


def _stopped(r, line: str, s: Slot):
    assert r.returncode == 1 and _last(r) == "DIE: " + line, r.stdout + r.stderr
    assert "ROUTERS COPY RAN" not in r.stdout and "THIS ONE GOES ON" not in r.stdout
    assert "carrying on with this one" not in r.stdout and "running v" not in r.stdout


def _unread(r, rv: str):
    """v0.181.356 (fix F2): the unattended stop for a SHA256SUMS that could not be read."""
    assert r.returncode == 12 and _last(r) == UNREAD.format(rv=rv), r.stdout + r.stderr
    assert "DIE:" not in r.stdout and "FOUNDRY_SETUP_SHA256" not in r.stdout and "FOUNDRY_ALLOW_UNVERIFIED" not in r.stdout
    assert "ROUTERS COPY RAN" not in r.stdout and "THIS ONE GOES ON" not in r.stdout
    assert "carrying on with this one" not in r.stdout and "running v" not in r.stdout


def _fetches(r, what: str) -> int:
    return len([x for x in _stubs(r.stdout) if x.startswith("fetch ") and what in x])


# ------------------------------------------------------------------ a match runs the copy

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("sums_as", ["bytes", "text"])
def test_a_match_runs_the_routers_copy_with_its_checked_pins(tmp_path, shell, sums_as):
    s = Slot(tmp_path, shell)
    r = s.run(SUMS_AS=sums_as)
    _ran(r, pins=True)
    assert "OK: v0.181.356's install/slot.ps1 matches its published SHA-256" in r.stdout
    assert "OK: v0.181.356's install/pins.env matches its published SHA-256" in r.stdout
    # both checks before the copy runs, SHA256SUMS read once (20 s)
    out = r.stdout
    assert out.index("install/slot.ps1 matches") < out.index("install/pins.env matches") \
        < out.index("running v0.181.356's installer") < out.index("ROUTERS COPY RAN")
    assert _fetches(r, "/SHA256SUMS") == 1
    assert f"STUB fetch {SUMS_URL.format(rv='0.181.356')} timeout=20" in out
    # hex in any case, a '*' before the path, CRLF lines
    s.set_sums(f"{GOOD_PINS.upper()} *install/pins.env\r\n{GOOD_SLOT.upper()} *install/slot.ps1\r\n")
    _ran(s.run(SUMS_AS=sums_as), pins=True)
    # an unattended run (the slot's self-upgrade) runs a matching copy too
    s.set_sums(f"{GOOD_SLOT}  install/slot.ps1\n{GOOD_PINS}  install/pins.env\n")
    _ran(s.run("0.181.357", unattended=True, SUMS_AS=sums_as), pins=True)


# ------------------------------------------------------------------ a mismatch stops, nothing run

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_mismatch_of_slot_ps1_stops_before_the_copy_runs(tmp_path, shell):
    s = Slot(tmp_path, shell)
    s.set_sums(f"{GOOD_PINS}  install/pins.env\n{'c' * 64}  install/slot.ps1\n")
    for unattended in (False, True):
        r = s.run(unattended=unattended)
        got = GOOD_SLOT.upper()
        _stopped(r, f"v0.181.356's install/slot.ps1 has SHA-256 {got}, not the published {'c' * 64}: stopped, nothing changed", s)
        assert not (s.work / "slot.ps1").exists()                      # the copy removed
        assert "install/pins.env matches" not in r.stdout              # stopped at the first
    # a pin by hand that does not match stops the same way
    s.set_sums(f"{GOOD_PINS}  install/pins.env\n{GOOD_SLOT}  install/slot.ps1\n")
    r = s.run(FOUNDRY_SETUP_SHA256="0" * 64)
    _stopped(r, f"v0.181.356's install/slot.ps1 has SHA-256 {GOOD_SLOT.upper()}, not the published {'0' * 64}: stopped, nothing changed", s)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_mismatch_of_pins_env_stops_before_the_copy_runs(tmp_path, shell):
    s = Slot(tmp_path, shell)
    s.set_sums(f"{GOOD_SLOT}  install/slot.ps1\n{'d' * 64}  install/pins.env\n")
    for rv in ("0.181.356", "0.181.300"):
        if rv == "0.181.300":
            s.set_sums(f"{'d' * 64}  install/pins.env\n")                 # a release before slot.ps1's line
        r = s.run(rv)
        _stopped(r, f"v{rv}'s install/pins.env has SHA-256 {GOOD_PINS.upper()}, not the published {'d' * 64}: stopped, nothing changed", s)
        assert not (s.work / "pins.env").exists()                      # removed: the copy never reads it


# ------------------------------------------------------------------ no line, no SHA256SUMS

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("rv", ["0.181.356", "0.181.357", "0.182.0", "1.0.0"])
def test_no_line_or_no_sha256sums_stops_from_v0_181_356(tmp_path, shell, rv):
    s = Slot(tmp_path, shell)
    stop = CANNOT.format(rv=rv, path="install/slot.ps1")
    # SHA256SUMS cannot be read (a release still being built, the network)
    _stopped(s.run(rv, SUMS_FAIL="404 Not Found"), stop, s)
    # read, with no line for install/slot.ps1: the full repo path counts, not the file name
    for sums in (f"{GOOD_PINS}  install/pins.env\n",
                 f"{GOOD_PINS}  install/pins.env\n{GOOD_SLOT}  slot.ps1\n",
                 f"{GOOD_PINS}  install/pins.env\n{GOOD_SLOT}  other/install/slot.ps1\n",
                 f"{GOOD_PINS}  install/pins.env\n{GOOD_SLOT}  install/slot.ps1.bak\n",
                 f"{GOOD_PINS}  install/pins.env\n{GOOD_SLOT}  Install/Slot.ps1\n",
                 ""):
        s.set_sums(sums)
        _stopped(s.run(rv), NOLINE.format(rv=rv, path="install/slot.ps1"), s)
    assert (s.work / "slot.ps1").exists()                              # fetched, never run


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_release_with_slot_ps1_but_no_pins_line_stops(tmp_path, shell):
    s = Slot(tmp_path, shell)
    s.set_sums(f"{GOOD_SLOT}  install/slot.ps1\n")
    r = s.run()
    # check of the fixes F4: pins.env takes no pin, so only FOUNDRY_ALLOW_UNVERIFIED is named
    _stopped(r, "v0.181.356's SHA256SUMS has no line for install/pins.env: stopped, nothing changed. "
                "Run unverified with FOUNDRY_ALLOW_UNVERIFIED=1", s)
    assert "OK: v0.181.356's install/slot.ps1 matches its published SHA-256" in r.stdout


# ------------------------------------------------------------------ by hand: pin or unverified

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_foundry_setup_sha256_pins_the_copy_by_hand(tmp_path, shell):
    s = Slot(tmp_path, shell)
    # no SHA256SUMS: the pin verifies the copy, and the unchecked pins.env is left out
    r = s.run(SUMS_FAIL="404", FOUNDRY_SETUP_SHA256=GOOD_SLOT.upper())
    _ran(r, pins=False)
    assert "OK: v0.181.356's install/slot.ps1 matches its published SHA-256" in r.stdout
    assert "WARN: v0.181.356's pins.env could not be checked: left out" in r.stdout
    # SHA256SUMS read: the pin stands for slot.ps1, pins.env is still checked against SHA256SUMS
    s.set_sums(f"{'e' * 64}  install/slot.ps1\n{GOOD_PINS}  install/pins.env\n")
    r = s.run(FOUNDRY_SETUP_SHA256=f"  {GOOD_SLOT}  ")
    _ran(r, pins=True)
    assert "OK: v0.181.356's install/pins.env matches its published SHA-256" in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_foundry_allow_unverified_runs_it_by_hand_with_a_loud_warning(tmp_path, shell):
    s = Slot(tmp_path, shell)
    r = s.run(SUMS_FAIL="404", FOUNDRY_ALLOW_UNVERIFIED="1")
    _ran(r, pins=False)                                                # pins.env left out
    assert "WARN: !!! v0.181.356's install/slot.ps1 is NOT VERIFIED: its SHA256SUMS could not be read, and" in r.stdout
    assert "WARN: !!! FOUNDRY_ALLOW_UNVERIFIED=1 uses it anyway on GitHub's TLS alone" in r.stdout
    assert "WARN: v0.181.356's pins.env could not be checked: left out" in r.stdout
    # read, with no line for it: said so
    s.set_sums(f"{GOOD_PINS}  install/pins.env\n")
    r = s.run(FOUNDRY_ALLOW_UNVERIFIED="1")
    _ran(r, pins=True)
    assert "WARN: !!! v0.181.356's install/slot.ps1 is NOT VERIFIED: its SHA256SUMS has no line for it, and" in r.stdout
    # only 1 counts
    _stopped(s.run(SUMS_FAIL="404", FOUNDRY_ALLOW_UNVERIFIED="yes"), CANNOT.format(rv="0.181.356", path="install/slot.ps1"), s)
    # a mismatch is never let through
    s.set_sums(f"{'c' * 64}  install/slot.ps1\n{GOOD_PINS}  install/pins.env\n")
    r = s.run(FOUNDRY_ALLOW_UNVERIFIED="1")
    assert r.returncode == 1 and "has SHA-256" in _last(r) and "ROUTERS COPY RAN" not in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_unattended_ignores_the_pin_and_allow_unverified(tmp_path, shell):
    s = Slot(tmp_path, shell)
    for env in ({"FOUNDRY_SETUP_SHA256": GOOD_SLOT}, {"FOUNDRY_ALLOW_UNVERIFIED": "1"},
                {"FOUNDRY_SETUP_SHA256": GOOD_SLOT, "FOUNDRY_ALLOW_UNVERIFIED": "1"}):
        r = s.run(unattended=True, SUMS_FAIL="404", **env)
        _unread(r, "0.181.356")                                        # v0.181.356 (fix F2): exit 12
        assert "NOT VERIFIED" not in r.stdout
    # a pin never stands in for the published line: a wrong line stops an unattended run
    s.set_sums(f"{'c' * 64}  install/slot.ps1\n{GOOD_PINS}  install/pins.env\n")
    r = s.run(unattended=True, FOUNDRY_SETUP_SHA256=GOOD_SLOT)
    assert r.returncode == 1 and _last(r).startswith("DIE: v0.181.356's install/slot.ps1 has SHA-256 ")
    # a published slot.ps1 line but no pins.env line: allow-unverified does not let pins.env through
    s.set_sums(f"{GOOD_SLOT}  install/slot.ps1\n")
    r = s.run(unattended=True, FOUNDRY_ALLOW_UNVERIFIED="1")
    _stopped(r, NOLINE_U.format(rv="0.181.356", path="install/pins.env"), s)
    assert "FOUNDRY_ALLOW_UNVERIFIED=1" not in _last(r)


# ------------------------------------------------------------------ releases before v0.181.356

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("unattended", [False])
def test_a_release_before_v0_181_356_warns_and_runs(tmp_path, shell, unattended):
    s = Slot(tmp_path, shell)
    warn = ("WARN: v{rv} publishes no SHA-256 for install/slot.ps1 (releases before v0.181.356): "
            "using it on GitHub's TLS alone")
    # its SHA256SUMS has pins.env (since v0.181.300) and no slot.ps1: pins.env checked
    s.set_sums(f"{GOOD_PINS}  install/pins.env\n{'a' * 64}  install/workstation.ps1\n")
    r = s.run("0.181.355", unattended=unattended)
    _ran(r, pins=True)
    assert warn.format(rv="0.181.355") in r.stdout
    assert "OK: v0.181.355's install/pins.env matches its published SHA-256" in r.stdout
    # SHA256SUMS not read: the copy runs (warned), its pins.env is left out. v0.181.356 (fix F6):
    # the warning says SHA256SUMS was not read, never that the release publishes none
    r = s.run("0.181.355", unattended=unattended, SUMS_FAIL="404")
    _ran(r, pins=False)
    assert ("WARN: v0.181.355's SHA256SUMS could not be read, and releases before v0.181.356 publish no "
            "SHA-256 for install/slot.ps1: using it on GitHub's TLS alone") in r.stdout
    assert warn.format(rv="0.181.355") not in r.stdout
    assert "WARN: v0.181.355's pins.env could not be checked: left out" in r.stdout
    r = s.run("0.181.300", unattended=unattended, SUMS_FAIL="404")    # the first release with SHA256SUMS
    _ran(r, pins=False)
    assert "WARN: v0.181.300's SHA256SUMS could not be read, and releases before v0.181.356" in r.stdout
    # before SHA256SUMS existed (v0.181.300): both warned, pins.env used as before
    r = s.run("0.181.299", unattended=unattended, SUMS_FAIL="404")
    _ran(r, pins=True)
    assert warn.format(rv="0.181.299") in r.stdout
    assert ("WARN: v0.181.299 publishes no SHA-256 for install/pins.env (releases before v0.181.300): "
            "using it on GitHub's TLS alone") in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_an_unattended_run_never_runs_an_installer_with_no_published_sum(tmp_path, shell):
    """The slot's own upgrade stops where a run by hand would warn and run on TLS alone."""
    s = Slot(tmp_path, shell)
    s.set_sums(f"{GOOD_PINS}  install/pins.env\n{'a' * 64}  install/workstation.ps1\n")
    for rv, fail in (("0.181.355", ""), ("0.181.355", "404"), ("0.181.299", "404")):
        r = s.run(rv, unattended=True, SUMS_FAIL=fail)
        _stopped(r, f"v{rv} publishes no SHA-256 for install/slot.ps1 (releases before v0.181.356): "
                    "an unattended run never runs an unchecked installer (run install\\slot.ps1 "
                    "-Repair by hand)", s)


# ------------------------------------------------------------------ fix F2: unattended, SHA256SUMS not read

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("rv", ["0.181.356", "0.181.357", "1.0.0"])
def test_an_unattended_run_whose_sha256sums_cannot_be_read_exits_12(tmp_path, shell, rv):
    """v0.181.356 (fix F2): the slot's self-upgrade tries again later: exit 12 with Die's line,
    naming neither FOUNDRY_SETUP_SHA256 nor FOUNDRY_ALLOW_UNVERIFIED (ignored there); the run's
    finally still runs. A SHA256SUMS that was read stays exit 1 with its own text; by hand the text
    is unchanged."""
    s = Slot(tmp_path, shell)
    for fail in ("404 Not Found", "The operation has timed out"):
        _unread(s.run(rv, unattended=True, SUMS_FAIL=fail), rv)
    assert (s.work / "slot.ps1").exists()                              # fetched, never run
    # Die's way out: the run's finally (the slot lock, the work folder) still runs
    fin = s.text.replace("$Router = 'http://10.0.0.2:11435'\n", "$Router = 'http://10.0.0.2:11435'\ntry {\n", 1) \
        + "} finally { [Console]::Out.WriteLine('FINALLY RAN') }\n"
    f = tmp_path / "fin.ps1"
    f.write_text(fin, encoding="utf-8")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(f),
                        "-Repair", "-Unattended", "-LanesUser", "slotlanes", "-Root", str(s.root)],
                       capture_output=True, text=True, timeout=180, cwd=str(tmp_path),
                       env={**os.environ, "RV": rv, "NEW": str(s.new), "PINS": str(s.pins),
                            "SUMS": str(s.sums), "SUMS_FAIL": "404", "FOUNDRY_SETUP_SHA256": "",
                            "FOUNDRY_ALLOW_UNVERIFIED": "", "PINS_FAIL": "", "SAME": "", "SUMS_AS": ""})
    assert r.returncode == 12 and _last(r) == "FINALLY RAN", r.stdout + r.stderr
    assert UNREAD.format(rv=rv) in r.stdout
    # read, but no line for install/slot.ps1 (an empty file too): exit 1, its own text
    for sums in (f"{GOOD_PINS}  install/pins.env\n", ""):
        s.set_sums(sums)
        _stopped(s.run(rv, unattended=True), NOLINE_U.format(rv=rv, path="install/slot.ps1"), s)
    # read, with a wrong line: exit 1, the mismatch
    s.set_sums(f"{GOOD_PINS}  install/pins.env\n{'c' * 64}  install/slot.ps1\n")
    r = s.run(rv, unattended=True)
    _stopped(r, f"v{rv}'s install/slot.ps1 has SHA-256 {GOOD_SLOT.upper()}, not the published {'c' * 64}: stopped, nothing changed", s)
    # by hand, not read: unchanged (exit 1, the pin and FOUNDRY_ALLOW_UNVERIFIED named)
    _stopped(s.run(rv, SUMS_FAIL="404"), CANNOT.format(rv=rv, path="install/slot.ps1"), s)


def test_the_unread_stop_mirrors_die():
    sums = _sums_block()
    fn = sums[sums.index("function Exit-SumsUnread("):]
    fn = fn[:fn.index("\n}\n") + 3]
    assert 'Write-Host ("`nX v$Release\'s SHA256SUMS could not be read yet' in fn and "-ForegroundColor Red" in fn
    assert fn.rstrip().endswith("exit 12\n}")
    assert "FOUNDRY_SETUP_SHA256=" not in fn and "exit 1\n" not in fn
    # only unattended, only when SHA256SUMS was not read
    assert "if ($Unattended -and -not $script:SumsRead) { Exit-SumsUnread $Release }" in sums
    assert sums.index("Exit-SumsUnread $Release }") < sums.index('Die ("cannot read v$Release\'s SHA256SUMS')
    assert "$script:SumsRead = $true" in sums


# ------------------------------------------------------------------ the same copy, a failed fetch

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_same_copy_runs_no_check_and_no_copy(tmp_path, shell):
    s = Slot(tmp_path, shell)
    r = s.run(SAME="1", SUMS_FAIL="404")
    assert r.returncode == 0 and _last(r) == "THIS ONE GOES ON", r.stdout + r.stderr
    assert _fetches(r, "/SHA256SUMS") == 0
    assert "ROUTERS COPY RAN" not in r.stdout and "DIE:" not in r.stdout and "WARN:" not in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_failed_pins_download_leaves_nothing_for_the_copy(tmp_path, shell):
    s = Slot(tmp_path, shell)
    r = s.run(PINS_FAIL="connection reset")
    _ran(r, pins=False)                                                # the part written is gone
    assert "OK: v0.181.356's install/slot.ps1 matches its published SHA-256" in r.stdout
    # a failed fetch of the copy itself still carries on with this one, unchecked
    r = s.run(SUMS_FAIL="404", NEW=str(tmp_path / "missing.ps1"))
    assert r.returncode == 0 and _last(r) == "THIS ONE GOES ON", r.stdout + r.stderr
    assert "carrying on with this one" in r.stdout and _fetches(r, "/SHA256SUMS") == 0


# ------------------------------------------------------------------ the text

def test_the_check_sits_outside_the_fetchs_try_before_the_copy_runs():
    blk = _block("    if (-not $Matched) {", HAND)
    fetch = blk[blk.index("            try {\n                Invoke-WebRequest"):]
    catch = fetch.index("} catch { Warn \"could not fetch the router's installer")
    check = 'Test-PublishedHash $new $rv "install/slot.ps1" $SlotSumsFrom ([string]$env:FOUNDRY_SETUP_SHA256)'
    pins = 'Test-PublishedPins (Join-Path $work "pins.env") $rv'
    assert check not in fetch[:catch] and pins not in fetch[:catch]
    run = fetch[fetch.index("if ($runNew) {"):]
    assert run.index(check) < run.index(pins) < run.index("running v$rv's installer") < run.index("& $new @params")
    # only a copy that differs from this file is checked and run
    assert "if ((Get-FileHash $new).Hash -ne (Get-FileHash $PSCommandPath).Hash) { $runNew = $true }" in fetch[:catch]
    # the published files and the line rule
    sums = _sums_block()
    assert '$SumsFrom = [version]"0.181.300"' in sums and '$SlotSumsFrom = [version]"0.181.356"' in sums
    assert "/releases/download/v$Release/SHA256SUMS" in sums and "-TimeoutSec 20" in sums
    assert '-cmatch "^([0-9a-fA-F]{64})\\s+\\*?$name\\s*$"' in sums and "[regex]::Escape($Path)" in sums
    assert "if (-not $Unattended) { $want = ([string]$Pinned).Trim() }" in sums
    assert 'if (-not $Unattended -and $env:FOUNDRY_ALLOW_UNVERIFIED -eq "1")' in sums
    # the functions are defined before the hand-off uses them
    assert PS1.index("\nfunction Test-PublishedHash(") < PS1.index("    if (-not $Matched) {")


@pytest.mark.skipif(not SHELLS, reason="no PowerShell")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_installer_parses(shell):
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::"
                        f"ParseFile('{ROOT / 'install' / 'slot.ps1'}',[ref]$t,[ref]$e);$e.Count"],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.strip() == "0", r.stdout + r.stderr
