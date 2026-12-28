"""v0.181.358 (phase 8 R2a, D66): install/workstation.ps1 and install/slot.ps1 check the release's
SHA256SUMS against its signature (SHA256SUMS.sig, `ssh-keygen -Y verify`) once a release key is
pinned. R2a ships no key: `$ReleaseSigners = @()` and `$SigsFrom = ""`, so both installers fetch and
print exactly what v0.181.357 did, except that a router release that is not n.n.n now stops
(workstation.ps1, as slot.ps1 already did; Test-ReleaseAtLeast in both).

With a key pinned (review fixes): ssh-keygen is never taken from PATH (System32\\OpenSSH, then Git
for Windows, then Program Files\\OpenSSH: the first that knows -Y verify); the temp folder is made
with its own protected rights and its files with CreateNew; the signed text must hold
`@release  <n.n.n>` and `@file  SHA256SUMS`; a release before $SigsFrom counts as not signed; under
-Unattended a .sig that is not there yet is exit 12 like an unreadable one.

The installers never run here. Their sums functions (and the router's-copy hand-off blocks) are cut
from their text and run with -File under both PowerShells, with Invoke-WebRequest replaced to serve
a stand-in copy, pins.env, SHA256SUMS and SHA256SUMS.sig (or fail). Get-FileHash and ssh-keygen are
the real ones. The check is turned on by rewriting the two constant lines in the cut copy of the
text (never by an environment variable); the ssh-keygen search is pointed at a test folder the same
way. The keys are throwaway Ed25519 keys made by the real ssh-keygen in the test's own temp folder."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import tests.test_installer_sums_v356 as S356
from tests.test_installer_d62b_v354 import HEAD, SHELLS, _stubs, needs_ps
from tests.test_installer_d62b_v354 import PS1 as SLOT_PS1
from tests.test_installer_v355 import _last, _run_args
from tests.release_key import unpinned

ROOT = Path(__file__).resolve().parents[1]
PS1 = unpinned(SLOT_PS1)      # the check is pinned in copies (the shipped key: test_release_key_r2b_v364.py)
WS = unpinned((ROOT / "install" / "workstation.ps1").read_text(encoding="utf-8"))
CONSTS = '$ReleaseSigners = @()\n$SigsFrom = ""\n'
SYSDIR = "[Environment]::SystemDirectory"
_WIN_KG = Path(r"C:\Windows\System32\OpenSSH\ssh-keygen.exe")
_GIT_KG = Path(r"C:\Program Files\Git\usr\bin\ssh-keygen.exe")
KEYGEN = str(_WIN_KG) if _WIN_KG.is_file() else (str(_GIT_KG) if _GIT_KG.is_file() else "")
needs_kg = pytest.mark.skipif(not KEYGEN, reason="no ssh-keygen in System32\\OpenSSH or Git for Windows")
CSC = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")

SIGNED = "OK: v{rv}'s SHA256SUMS is signed by the release key"
BAD = ("v{rv}'s SHA256SUMS does not verify against its signature by the release key (SHA256SUMS.sig): "
       "stopped, nothing changed")
NOLINES = ("v{rv}'s SHA256SUMS is signed, but its signed lines do not name it (@release  {rv} and "
           "@file  SHA256SUMS): stopped, nothing changed")
NOSIG = ("v{rv}'s SHA256SUMS is not signed (no SHA256SUMS.sig): stopped, nothing changed. Try again in a "
         "few minutes (a release's files appear a few minutes after its tag), or run unverified with "
         "FOUNDRY_ALLOW_UNVERIFIED=1")
UNREADSIG = ("v{rv}'s SHA256SUMS has a signature (SHA256SUMS.sig) that could not be read: stopped, nothing "
             "changed. Try again in a few minutes (a release's files appear a few minutes after its tag), "
             "or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
UNREAD12 = ("X v{rv}'s SHA256SUMS.sig could not be read yet (a release's files appear a few minutes after "
            "its tag): the slot's upgrade tries again later, or run install\\slot.ps1 -Repair by hand")
TOOL = ("no ssh-keygen with -Y verify was found (it needs OpenSSH 8.1 or newer: Windows 11 or a recent "
        "Windows 10 has it in System32\\OpenSSH; or Git for Windows)")
NOKG = ("cannot check v{rv}'s SHA256SUMS signature: " + TOOL + ". Stopped, nothing changed: install one, or "
        "run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
NOKG_U = ("cannot check v{rv}'s SHA256SUMS signature: " + TOOL + ". Stopped, nothing changed: install one, "
          "then run install\\slot.ps1 -Repair by hand")
OLDER = ("v{rv} is older than v{sf}, the first release signed by the release key: stopped, nothing changed. "
         "Run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
OLDER_U = ("v{rv} is older than v{sf}, the first release signed by the release key: stopped, nothing changed "
           "(an unattended run never runs an unchecked installer: run install\\slot.ps1 -Repair by hand)")
NOTREL = "the router's release is not a release number (n.n.n): '{shown}'. Stopped, nothing fetched"
LOUD = "WARN: !!! FOUNDRY_ALLOW_UNVERIFIED=1 uses it anyway on GitHub's TLS alone"
RV = "0.181.358"
JUNK = ["x/../../../A/B/C", "0.181.358/../../../A/B/C", "0.181.358\n", "0.181.358 ", " 0.181.358", "0.181",
        "1.2.3.4", "v0.181.358", "0.181.358-rc1", "0.181.3a8", "1234567890.0.0", "\uff10.181.358"]

# the downloads stand-in: SHA256SUMS and SHA256SUMS.sig as bytes (pwsh) or as text with their
# RawContentStream (Windows PowerShell 5.1), a 404 with the status code a real answer carries
STUBS = r"""
function Invoke-Helper([string[]]$HelperArgs) { $global:LASTEXITCODE = 0; return $env:RV }
Add-Type -TypeDefinition 'public class FakeWebError : System.Exception { public object Response; public FakeWebError(string m, object r) : base(m) { Response = r; } }'
function Serve([string]$Path) {
    $b = [IO.File]::ReadAllBytes($Path)
    if ($env:SUMS_AS -eq 'text') {
        return [pscustomobject]@{ Content = [Text.Encoding]::ASCII.GetString($b); RawContentStream = (New-Object IO.MemoryStream (,$b)) }
    }
    return [pscustomobject]@{ Content = $b }
}
function Invoke-WebRequest {
    param([switch]$UseBasicParsing, [string]$OutFile, [int]$TimeoutSec, [Parameter(Position = 0)][string]$Uri)
    Rec "fetch $Uri timeout=$TimeoutSec"
    if ($Uri -like '*/SHA256SUMS') {
        if ($env:SUMS_FAIL) { throw $env:SUMS_FAIL }
        return (Serve $env:SUMS)
    }
    if ($Uri -like '*/SHA256SUMS.sig') {
        if ($OutFile) { throw "the .sig is read into memory, never written by Invoke-WebRequest" }
        if ($env:SIG_404) { throw (New-Object FakeWebError('404 Not Found', ([pscustomobject]@{ StatusCode = 404 }))) }
        if ($env:SIG_FAIL) { throw $env:SIG_FAIL }
        return (Serve $env:SIG)
    }
    if ($Uri -like '*/install/slot.ps1') {
        if ($env:SAME) { Copy-Item -LiteralPath $PSCommandPath -Destination $OutFile } else { Copy-Item -LiteralPath $env:NEW -Destination $OutFile }
        return
    }
    if ($Uri -like '*/install/pins.env') {
        Copy-Item -LiteralPath $env:PINS -Destination $OutFile
        return
    }
    throw "unexpected fetch $Uri"
}
"""


def _signed(body: str, rv: str = RV, eol: str = "\n") -> bytes:
    """A SHA256SUMS as CI writes it: the entries, then @release, @file and @commit."""
    return (body + f"@release  {rv}\n@file  SHA256SUMS\n@commit  {'f' * 40}\n").replace("\n", eol).encode()


def _search(text: str, sysdir: Path, pf: Path | None) -> str:
    """The ssh-keygen search pointed at test folders, in a copy of the cut text: sysdir for
    System32, pf for Program Files (None: no Program Files at all)."""
    assert text.count(SYSDIR) == 1
    text = text.replace(SYSDIR, f"'{sysdir}'", 1)
    setpf = f"$env:ProgramFiles = '{pf}'\n" if pf else "$env:ProgramFiles = $null\n"
    return text.replace(STUBS, STUBS + setpf, 1)


# ------------------------------------------------------------------ keys and signatures

def _kg(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    r = subprocess.run([KEYGEN, *args], capture_output=True, text=True, timeout=60, cwd=str(cwd))
    assert r.returncode == 0, r.stdout + r.stderr
    return r


class Keys:
    """Two throwaway Ed25519 keys in the test's temp folder: the release's and another."""

    def __init__(self, tmp_path: Path):
        self.dir = tmp_path / "keys"
        self.dir.mkdir()
        for name in ("rel", "other"):
            _kg("-q", "-t", "ed25519", "-N", "", "-C", f"test-{name}", "-f", str(self.dir / name), cwd=self.dir)
        self.pub = (self.dir / "rel.pub").read_text(encoding="utf-8").strip()
        self.other_pub = (self.dir / "other.pub").read_text(encoding="utf-8").strip()

    def sign(self, data: bytes, out: Path, key: str = "rel"):
        f = self.dir / "msg"
        f.write_bytes(data)
        (self.dir / "msg.sig").unlink(missing_ok=True)
        _kg("-Y", "sign", "-n", "foundry-release", "-f", str(self.dir / key), str(f), cwd=self.dir)
        shutil.copyfile(self.dir / "msg.sig", out)


def _pin(text: str, pubs, sigs_from: str = RV) -> str:
    """The constant lines rewritten in a copy of the cut text: the check on."""
    assert text.count(CONSTS) == 1
    keys = ", ".join(f'"{p}"' for p in pubs)
    return text.replace(CONSTS, f'$ReleaseSigners = @({keys})\n$SigsFrom = "{sigs_from}"\n', 1)


def _left(tt: Path) -> list:
    return [p.name for p in tt.iterdir()]


def _old_keygen(tmp_path: Path) -> Path:
    """An ssh-keygen.exe that answers -Y as OpenSSH before 8.1 does (Windows 10's inbox 7.7)."""
    if not CSC.is_file():
        pytest.skip("no csc.exe to build an old ssh-keygen stand-in")
    d = tmp_path / "oldkg"
    d.mkdir(exist_ok=True)
    src = d / "old.cs"
    src.write_text('class P { static int Main(string[] a) { System.Console.Error.WriteLine("unknown option -- Y");'
                   ' System.Console.Error.WriteLine("usage: ssh-keygen [-q] [-b bits] [-t type]"); return 1; } }',
                   encoding="ascii")
    exe = d / "ssh-keygen.exe"
    r = subprocess.run([str(CSC), "/nologo", f"/out:{exe}", str(src)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    return exe


# ------------------------------------------------------------------ slot.ps1 (the real hand-off)

class Slot(S356.Slot):
    def __init__(self, tmp_path: Path, shell: str, keys: Keys | None = None, sigs_from: str = RV):
        super().__init__(tmp_path, shell)
        assert self.text.count(S356.STUBS) == 1
        self.text = self.text.replace(S356.STUBS, STUBS, 1)
        if keys:
            self.text = _pin(self.text, [keys.pub], sigs_from)
        self.sig = tmp_path / "src" / "SHA256SUMS.sig"
        self.tt = tmp_path / "tt"
        self.tt.mkdir()

    def run(self, rv=RV, unattended=False, **env):
        base = {"SIG": str(self.sig), "SIG_404": "", "SIG_FAIL": "", "TMP": str(self.tt), "TEMP": str(self.tt)}
        return super().run(rv, unattended, **{**base, **env})


SLOT_BODY = f"{S356.GOOD_PINS}  install/pins.env\n{S356.GOOD_SLOT}  install/slot.ps1\n"


def _sig_fetches(r) -> int:
    return len([x for x in _stubs(r.stdout) if x.startswith("fetch ") and "SHA256SUMS.sig" in x])


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_slot_shipped_constants_fetch_no_sig_and_print_nothing_new(tmp_path, shell, eol):
    s = Slot(tmp_path, shell)
    # a SHA256SUMS ending with the signed lines (@release, @file, @commit) still matches by path
    s.sums.write_bytes(_signed(SLOT_BODY, eol=eol))
    for unattended in (False, True):
        for sums_as in ("bytes", "text"):
            r = s.run(RV, unattended=unattended, SUMS_AS=sums_as)
            S356._ran(r, pins=True)
            assert f"OK: v{RV}'s install/slot.ps1 matches its published SHA-256" in r.stdout
            assert _sig_fetches(r) == 0 and "signed by the release key" not in r.stdout
            assert "NOT VERIFIED" not in r.stdout and "SHA256SUMS.sig" not in r.stdout
            assert not _left(s.tt)                                     # no temp folder made
    # nothing new on the failing paths either: the v0.181.356 texts, and no .sig fetch
    r = s.run(RV, SUMS_FAIL="404")
    S356._stopped(r, S356.CANNOT.format(rv=RV, path="install/slot.ps1"), s)
    assert _sig_fetches(r) == 0
    S356._unread(s.run(RV, unattended=True, SUMS_FAIL="404"), RV)
    # an older release with no key pinned: as before (pins.env checked, slot.ps1 warned)
    r = s.run("0.181.355")
    S356._ran(r, pins=True)
    assert _sig_fetches(r) == 0 and "older than" not in r.stdout


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_a_good_signature_passes_and_the_parse_finds_the_line(tmp_path, shell):
    k = Keys(tmp_path)
    s = Slot(tmp_path, shell, k)
    data = _signed(SLOT_BODY)
    s.sums.write_bytes(data)
    k.sign(data, s.sig)
    for unattended in (False, True):
        for sums_as in ("bytes", "text"):
            r = s.run(RV, unattended=unattended, SUMS_AS=sums_as)
            S356._ran(r, pins=True)
            out = r.stdout
            assert SIGNED.format(rv=RV) in out
            assert out.index(SIGNED.format(rv=RV)) < out.index("install/slot.ps1 matches its published") \
                < out.index("install/pins.env matches its published") < out.index("ROUTERS COPY RAN")
            assert _sig_fetches(r) == 1
            assert f"STUB fetch {S356.SUMS_URL.format(rv=RV)}.sig timeout=20" in out
            assert not _left(s.tt)                                     # the temp folder removed
    # CRLF lines, signed as they are: the exact bytes are verified
    data = _signed(SLOT_BODY, eol="\r\n")
    s.sums.write_bytes(data)
    k.sign(data, s.sig)
    S356._ran(s.run(RV), pins=True)
    # a later release is checked too (its own @release line)
    data = _signed(SLOT_BODY, rv="0.181.360")
    s.sums.write_bytes(data)
    k.sign(data, s.sig)
    r = s.run("0.181.360")
    S356._ran(r, pins=True)
    assert SIGNED.format(rv="0.181.360") in r.stdout


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_a_signature_that_does_not_verify_always_stops(tmp_path, shell):
    k = Keys(tmp_path)
    s = Slot(tmp_path, shell, k)
    data = _signed(SLOT_BODY)
    # tampered: signed, then one byte more (a trailing newline)
    k.sign(data, s.sig)
    s.sums.write_bytes(data + b"\n")
    cases = [dict(), dict(FOUNDRY_ALLOW_UNVERIFIED="1")]
    for env in cases:
        for unattended in (False, True):
            r = s.run(RV, unattended=unattended, **env)
            S356._stopped(r, BAD.format(rv=RV), s)
            assert "matches its published" not in r.stdout and not _left(s.tt)
    # another key's signature
    s.sums.write_bytes(data)
    k.sign(data, s.sig, key="other")
    for env in cases:
        S356._stopped(s.run(RV, **env), BAD.format(rv=RV), s)
    # garbage for a signature
    s.sig.write_bytes(b"not a signature\n")
    S356._stopped(s.run(RV, FOUNDRY_ALLOW_UNVERIFIED="1"), BAD.format(rv=RV), s)


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_the_signed_text_must_name_the_release_and_the_file(tmp_path, shell):
    k = Keys(tmp_path)
    s = Slot(tmp_path, shell, k)
    commit = f"@commit  {'f' * 40}\n"
    for body in (SLOT_BODY + commit,                                                   # no lines
                 SLOT_BODY + "@release  0.181.357\n@file  SHA256SUMS\n" + commit,     # another release
                 SLOT_BODY + f"@release  {RV}\n" + commit,                             # no @file
                 SLOT_BODY + f"@release  {RV}\n@file  ASSETS.SHA256SUMS\n" + commit,   # another file
                 SLOT_BODY + f"@release {RV}\n@file  SHA256SUMS\n" + commit,           # one space
                 SLOT_BODY + f"@release  {RV}\n@release  0.181.359\n@file  SHA256SUMS\n" + commit):
        data = body.encode()
        s.sums.write_bytes(data)
        k.sign(data, s.sig)
        for env in (dict(), dict(FOUNDRY_ALLOW_UNVERIFIED="1")):
            for unattended in (False, True):
                r = s.run(RV, unattended=unattended, **env)
                S356._stopped(r, NOLINES.format(rv=RV), s)
                assert "signed by the release key" not in r.stdout and not _left(s.tt)


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_a_missing_or_unreadable_sig(tmp_path, shell):
    k = Keys(tmp_path)
    s = Slot(tmp_path, shell, k)
    s.sums.write_bytes(_signed(SLOT_BODY))
    # by hand: stops, each with its own text
    S356._stopped(s.run(RV, SIG_404="1"), NOSIG.format(rv=RV), s)
    S356._stopped(s.run(RV, SIG_FAIL="The operation has timed out"), UNREADSIG.format(rv=RV), s)
    # by hand with FOUNDRY_ALLOW_UNVERIFIED=1: a loud warning, and the copy runs on the sums read
    for env, what in ((dict(SIG_404="1"), "it is not signed (no SHA256SUMS.sig)"),
                      (dict(SIG_FAIL="timed out"), "it has a signature (SHA256SUMS.sig) that could not be read")):
        r = s.run(RV, FOUNDRY_ALLOW_UNVERIFIED="1", **env)
        S356._ran(r, pins=True)
        assert f"WARN: !!! v{RV}'s SHA256SUMS is NOT VERIFIED: {what}, and" in r.stdout and LOUD in r.stdout
        assert f"OK: v{RV}'s install/slot.ps1 matches its published SHA-256" in r.stdout
        assert "signed by the release key" not in r.stdout
        # only 1 counts
        S356._stopped(s.run(RV, FOUNDRY_ALLOW_UNVERIFIED="yes", **env),
                      (NOSIG if "SIG_404" in env else UNREADSIG).format(rv=RV), s)
    # unattended: the variable is never taken; a .sig not there yet (it may still be uploading)
    # or unreadable is exit 12, a wait
    for allow in ("", "1"):
        for env in (dict(SIG_404="1"), dict(SIG_FAIL="timed out")):
            r = s.run(RV, unattended=True, FOUNDRY_ALLOW_UNVERIFIED=allow, **env)
            assert r.returncode == 12 and _last(r) == UNREAD12.format(rv=RV), r.stdout + r.stderr
            assert "DIE:" not in r.stdout and "NOT VERIFIED" not in r.stdout and "ROUTERS COPY RAN" not in r.stdout
            assert not _left(s.tt)
    # SHA256SUMS itself not read: the v0.181.356 rules decide, no .sig fetched
    r = s.run(RV, SUMS_FAIL="404")
    S356._stopped(r, S356.CANNOT.format(rv=RV, path="install/slot.ps1"), s)
    assert _sig_fetches(r) == 0
    S356._unread(s.run(RV, unattended=True, SUMS_FAIL="404"), RV)


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_ssh_keygen_is_never_taken_from_path(tmp_path, shell):
    k = Keys(tmp_path)
    s = Slot(tmp_path, shell, k)
    base = s.text
    data = _signed(SLOT_BODY)
    s.sums.write_bytes(data)
    k.sign(data, s.sig)
    sysdir, pf = tmp_path / "sys32", tmp_path / "pf"
    (sysdir / "OpenSSH").mkdir(parents=True)
    pf.mkdir()
    # none in the three places: it stops, even with a working ssh-keygen on PATH
    s.text = _search(base, sysdir, pf)
    path = str(Path(KEYGEN).parent) + ";C:\\Windows\\System32"
    S356._stopped(s.run(RV, PATH=path), NOKG.format(rv=RV), s)
    S356._stopped(s.run(RV, unattended=True, FOUNDRY_ALLOW_UNVERIFIED="1", PATH=path), NOKG_U.format(rv=RV), s)
    r = s.run(RV, FOUNDRY_ALLOW_UNVERIFIED="1")
    S356._ran(r, pins=True)
    assert f"WARN: !!! v{RV}'s SHA256SUMS is NOT VERIFIED: {TOOL}, and" in r.stdout and LOUD in r.stdout
    s.text = _search(base, sysdir, None)                               # no Program Files at all
    S356._stopped(s.run(RV), NOKG.format(rv=RV), s)
    assert not _left(s.tt)


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_the_first_ssh_keygen_that_can_verify_is_used(tmp_path, shell):
    k = Keys(tmp_path)
    s = Slot(tmp_path, shell, k)
    base = s.text
    data = _signed(SLOT_BODY)
    s.sums.write_bytes(data)
    k.sign(data, s.sig)
    sysdir, pf = tmp_path / "sys32", tmp_path / "pf"
    (sysdir / "OpenSSH").mkdir(parents=True)
    # System32's is OpenSSH 7.7 (no -Y verify), none other: stopped
    shutil.copyfile(_old_keygen(tmp_path), sysdir / "OpenSSH" / "ssh-keygen.exe")
    (pf / "Git" / "usr" / "bin").mkdir(parents=True)
    s.text = _search(base, sysdir, pf)
    S356._stopped(s.run(RV), NOKG.format(rv=RV), s)
    # a working one in Program Files\OpenSSH (the last place) is used
    (pf / "OpenSSH").mkdir()
    if _WIN_KG.is_file():
        shutil.copyfile(_WIN_KG, pf / "OpenSSH" / "ssh-keygen.exe")
        r = s.run(RV)
        S356._ran(r, pins=True)
        assert SIGNED.format(rv=RV) in r.stdout
    # the real places: Windows' own (System32\OpenSSH), else Git for Windows'
    if _GIT_KG.is_file():
        s.text = _search(base, sysdir, Path(r"C:\Program Files"))
        r = s.run(RV)
        S356._ran(r, pins=True)
        assert SIGNED.format(rv=RV) in r.stdout
    s.text = base
    r = s.run(RV)
    S356._ran(r, pins=True)
    assert SIGNED.format(rv=RV) in r.stdout


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_a_release_before_sigs_from_counts_as_not_signed(tmp_path, shell):
    k = Keys(tmp_path)
    s = Slot(tmp_path, shell, k, sigs_from="0.181.360")
    s.sums.write_bytes(_signed(SLOT_BODY, rv="0.181.358"))
    for rv in ("0.181.358", "0.181.359", "0.181.300"):
        # nothing fetched for its signature; by hand it stops (a downgrade), read or not
        for env in (dict(), dict(SUMS_FAIL="404")):
            r = s.run(rv, **env)
            S356._stopped(r, OLDER.format(rv=rv, sf="0.181.360"), s)
            assert _sig_fetches(r) == 0
        # unattended: exit 1, the variable ignored
        r = s.run(rv, unattended=True, FOUNDRY_ALLOW_UNVERIFIED="1")
        S356._stopped(r, OLDER_U.format(rv=rv, sf="0.181.360"), s)
    # by hand with FOUNDRY_ALLOW_UNVERIFIED=1: loud, and the older rules then decide
    r = s.run("0.181.358", FOUNDRY_ALLOW_UNVERIFIED="1")
    S356._ran(r, pins=True)
    assert ("WARN: !!! v0.181.358's SHA256SUMS is NOT VERIFIED: releases before v0.181.360 are not signed, "
            "and") in r.stdout and LOUD in r.stdout
    assert _sig_fetches(r) == 0
    # from $SigsFrom on it is checked
    S356._stopped(s.run("0.181.360", SIG_404="1"), NOSIG.format(rv="0.181.360"), s)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_a_router_release_that_is_not_n_n_n_stops_before_any_fetch(tmp_path, shell):
    s = Slot(tmp_path, shell)
    for junk in JUNK:
        r = s.run(junk)
        shown = junk.replace("\n", "?").replace("\uff10", "?")
        S356._stopped(r, NOTREL.format(shown=shown), s)
        assert not [x for x in _stubs(r.stdout) if x.startswith("fetch ")], junk


# ------------------------------------------------------------------ workstation.ps1

def _ws_fn(name: str) -> str:
    i = WS.index(f"\nfunction {name}(")
    return WS[i + 1:WS.index("\n", i + 1)] + "\n"


def _ws_block() -> str:
    a = WS.index("# B11 (v0.181.300;")
    return WS[a:WS.index("# -Uninstall deletes under -Root", a)]


def _ws_text(tail: str = "") -> str:
    return (HEAD + _ws_fn("Format-Shown") + _ws_block() + STUBS
            + "Test-PublishedHash $env:FILE $env:RV\nTest-PublishedPins $env:PINSFILE $env:RV\n"
            + "[Console]::Out.WriteLine('WS GOES ON pins=' + [string](Test-Path -LiteralPath $env:PINSFILE))\n" + tail)


WS_FILE = b"# the router's copy of workstation.ps1\r\n"
WS_PINS = b"GIT_WINDOWS_VERSION=2.56.1.2\n"
WS_BODY = (f"{hashlib.sha256(WS_FILE).hexdigest()}  install/workstation.ps1\n"
           f"{hashlib.sha256(WS_PINS).hexdigest()}  install/pins.env\n")


class Ws:
    def __init__(self, tmp_path: Path, shell: str, keys: Keys | None = None, sigs_from: str = RV, tail: str = ""):
        self.tmp, self.shell = tmp_path, shell
        self.src = tmp_path / "src"
        self.src.mkdir()
        self.file, self.pinsfile = self.src / "workstation.ps1", self.src / "pins.env"
        self.sums, self.sig = self.src / "SHA256SUMS", self.src / "SHA256SUMS.sig"
        self.sums.write_bytes(WS_BODY.encode())
        self.tt = tmp_path / "tt"
        self.tt.mkdir()
        self.text = _ws_text(tail)
        if keys:
            self.text = _pin(self.text, [keys.pub], sigs_from)

    def run(self, rv=RV, **env):
        self.file.write_bytes(WS_FILE)
        self.pinsfile.write_bytes(WS_PINS)
        base = {"RV": rv, "FILE": str(self.file), "PINSFILE": str(self.pinsfile), "SUMS": str(self.sums),
                "SIG": str(self.sig), "SUMS_FAIL": "", "SUMS_AS": "", "SIG_404": "", "SIG_FAIL": "",
                "FOUNDRY_ALLOW_UNVERIFIED": "", "TMP": str(self.tt), "TEMP": str(self.tt)}
        return _run_args(self.shell, self.tmp, self.text, [], {**base, **env})


def _ws_ok(r, rv=RV):
    assert r.returncode == 0 and "WS GOES ON pins=True" in r.stdout, r.stdout + r.stderr
    assert f"OK: v{rv}'s install/workstation.ps1 matches its published SHA-256" in r.stdout
    assert f"OK: v{rv}'s install/pins.env matches its published SHA-256" in r.stdout


def _ws_stop(r, line):
    assert r.returncode == 1 and _last(r) == "DIE: " + line, r.stdout + r.stderr
    assert "WS GOES ON" not in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_ws_shipped_constants_fetch_no_sig_and_print_nothing_new(tmp_path, shell, eol):
    w = Ws(tmp_path, shell)
    w.sums.write_bytes(_signed(WS_BODY, eol=eol))
    for sums_as in ("bytes", "text"):
        r = w.run(SUMS_AS=sums_as)
        _ws_ok(r)
        assert _last(r) == "WS GOES ON pins=True"
        assert _sig_fetches(r) == 0 and "signed by the release key" not in r.stdout
        assert "NOT VERIFIED" not in r.stdout and "SHA256SUMS.sig" not in r.stdout and "WARN:" not in r.stdout
        assert not _left(w.tt)
    r = w.run(SUMS_FAIL="404")
    _ws_stop(r, S356.CANNOT.format(rv=RV, path="install/workstation.ps1"))
    assert _sig_fetches(r) == 0
    _ws_ok(w.run("0.181.300"), "0.181.300")


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_ws_a_good_signature_passes_in_a_private_folder(tmp_path, shell):
    # the temp folder kept for a look (cleanup cut from this copy only): its rights and files
    tail = r"""
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
foreach ($d in @(Get-ChildItem -LiteralPath $env:TMP -Directory)) {
    $a = Get-Acl -LiteralPath $d.FullName
    $rules = @($a.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
    $ids = @($rules | ForEach-Object { $_.IdentityReference.Value -replace [regex]::Escape($me), 'ME' } | Sort-Object)
    $full = @($rules | Where-Object { $_.FileSystemRights -ne 'FullControl' -or $_.AccessControlType -ne 'Allow' -or $_.IsInherited }).Count
    [Console]::Out.WriteLine('DIR ' + $d.Name.Substring(0, 12) + ' protected=' + $a.AreAccessRulesProtected + ' ids=' + ($ids -join ',') + ' other=' + $full)
    [Console]::Out.WriteLine('FILES ' + ((Get-ChildItem -LiteralPath $d.FullName | ForEach-Object { $_.Name } | Sort-Object) -join ','))
}
"""
    k = Keys(tmp_path)
    w = Ws(tmp_path, shell, k, tail=tail)
    data = _signed(WS_BODY)
    w.sums.write_bytes(data)
    k.sign(data, w.sig)
    for sums_as in ("bytes", "text"):
        r = w.run(SUMS_AS=sums_as)
        _ws_ok(r)
        out = r.stdout
        assert out.index(SIGNED.format(rv=RV)) < out.index("install/workstation.ps1 matches its published")
        assert _sig_fetches(r) == 1 and not _left(w.tt)
    cleanup = "        Remove-Item -Recurse -Force -LiteralPath $tmp -ErrorAction SilentlyContinue\n"
    assert w.text.count(cleanup) == 1
    w.text = w.text.replace(cleanup, "", 1)
    r = w.run()
    _ws_ok(r)
    assert "DIR foundry-sig- protected=True ids=ME,S-1-5-18,S-1-5-32-544 other=0" in r.stdout, r.stdout
    assert "FILES SHA256SUMS.sig,allowed_signers" in r.stdout or "FILES allowed_signers,SHA256SUMS.sig" in r.stdout
    assert len(_left(w.tt)) == 1


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_ws_a_signature_that_does_not_verify_or_names_another_release_stops(tmp_path, shell):
    k = Keys(tmp_path)
    w = Ws(tmp_path, shell, k)
    data = _signed(WS_BODY)
    k.sign(data, w.sig)
    w.sums.write_bytes(data.replace(b"install/pins.env", b"install/pins.env "))
    for allow in ("", "1"):
        _ws_stop(w.run(FOUNDRY_ALLOW_UNVERIFIED=allow), BAD.format(rv=RV))
    w.sums.write_bytes(data)
    k.sign(data, w.sig, key="other")
    for allow in ("", "1"):
        _ws_stop(w.run(FOUNDRY_ALLOW_UNVERIFIED=allow), BAD.format(rv=RV))
    # a good signature over another release's SHA256SUMS
    data = _signed(WS_BODY, rv="0.181.359")
    w.sums.write_bytes(data)
    k.sign(data, w.sig)
    for allow in ("", "1"):
        _ws_stop(w.run(FOUNDRY_ALLOW_UNVERIFIED=allow), NOLINES.format(rv=RV))
    assert not _left(w.tt)
    # both keys pinned: the other key's signature is good
    data = _signed(WS_BODY)
    w.sums.write_bytes(data)
    k.sign(data, w.sig, key="other")
    w.text = _pin(_ws_text(), [k.pub, k.other_pub])
    _ws_ok(w.run())


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_ws_a_missing_or_unreadable_sig_no_ssh_keygen_and_an_older_release(tmp_path, shell):
    k = Keys(tmp_path)
    w = Ws(tmp_path, shell, k)
    base = w.text
    data = _signed(WS_BODY)
    w.sums.write_bytes(data)
    k.sign(data, w.sig)
    _ws_stop(w.run(SIG_404="1"), NOSIG.format(rv=RV))
    _ws_stop(w.run(SIG_FAIL="timed out"), UNREADSIG.format(rv=RV))
    r = w.run(SIG_404="1", FOUNDRY_ALLOW_UNVERIFIED="1")
    _ws_ok(r)
    assert f"WARN: !!! v{RV}'s SHA256SUMS is NOT VERIFIED: it is not signed (no SHA256SUMS.sig), and" in r.stdout
    assert LOUD in r.stdout
    r = w.run(SIG_FAIL="timed out", FOUNDRY_ALLOW_UNVERIFIED="1")
    _ws_ok(r)
    assert "that could not be read, and" in r.stdout
    # no ssh-keygen in the three places (one on PATH is never taken)
    sysdir = tmp_path / "sys32"
    (sysdir / "OpenSSH").mkdir(parents=True)
    w.text = _search(base, sysdir, tmp_path / "pf")
    _ws_stop(w.run(PATH=f"{Path(KEYGEN).parent};C:\\Windows\\System32"), NOKG.format(rv=RV))
    r = w.run(FOUNDRY_ALLOW_UNVERIFIED="1")
    _ws_ok(r)
    assert f"NOT VERIFIED: {TOOL}, and" in r.stdout
    assert not _left(w.tt)
    # a release before $SigsFrom counts as not signed: nothing fetched for it
    w.text = _pin(_ws_text(), [k.pub], "0.181.360")
    for env in (dict(), dict(SUMS_FAIL="404")):
        r = w.run("0.181.359", **env)
        _ws_stop(r, OLDER.format(rv="0.181.359", sf="0.181.360"))
        assert _sig_fetches(r) == 0
    r = w.run("0.181.359", FOUNDRY_ALLOW_UNVERIFIED="1")
    _ws_ok(r, "0.181.359")
    assert "NOT VERIFIED: releases before v0.181.360 are not signed, and" in r.stdout and _sig_fetches(r) == 0


def _ws_handoff(work: Path) -> str:
    blk = WS[WS.index("    if (-not $Matched -and -not $env:FOUNDRY_REPO) {"):
             WS.index("    # ------------------------------------------------------------------------------ 2. enroll")]
    return (HEAD + _ws_fn("Format-Shown") + _ws_block() + STUBS
            + f"$work = '{work}'\n$Matched = $false\n$Router = 'http://10.0.0.2:11435'\n" + blk
            + "[Console]::Out.WriteLine('THIS ONE GOES ON')\n")


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_ws_a_router_release_that_is_not_n_n_n_stops_before_any_fetch(tmp_path, shell):
    """The review's HIGH item: over an http router a forged release such as x/../../../A/B/C made
    the raw URL another repository's, and Test-ReleaseAtLeast read it as older (warn and run)."""
    work = tmp_path / "work"
    work.mkdir()
    text = _ws_handoff(work)
    env0 = {"FOUNDRY_REPO": "", "SUMS": "", "SUMS_FAIL": "404", "SIG": "", "SIG_404": "", "SIG_FAIL": "",
            "SUMS_AS": "", "NEW": "", "PINS": "", "SAME": "", "FOUNDRY_ALLOW_UNVERIFIED": "1"}
    for junk in JUNK:
        r = _run_args(shell, tmp_path, text, [], {**env0, "RV": junk})
        shown = junk.replace("\n", "?").replace("\uff10", "?")
        assert r.returncode == 1 and _last(r) == "DIE: " + NOTREL.format(shown=shown), r.stdout + r.stderr
        assert not [x for x in _stubs(r.stdout) if x.startswith("fetch ")], junk
    # no release read: carries on with this one, nothing fetched (as before)
    r = _run_args(shell, tmp_path, text, [], {**env0, "RV": ""})
    assert r.returncode == 0 and _last(r) == "THIS ONE GOES ON", r.stdout + r.stderr


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("script", ["slot", "ws"])
def test_test_release_at_least_never_reads_a_non_version_as_older(tmp_path, shell, script):
    if script == "slot":
        fns = S356._fn("Format-Shown") + S356._fn("Test-ReleaseAtLeast")
    else:
        i = WS.index("\nfunction Test-ReleaseAtLeast(")
        fns = _ws_fn("Format-Shown") + WS[i + 1:WS.index("\n}\n", i) + 3]
    text = (HEAD + fns + "[Console]::Out.WriteLine('AT ' + (Test-ReleaseAtLeast $env:RV ([version]'0.181.300')))\n")
    for rv, want in (("0.181.299", "False"), ("0.181.300", "True"), ("1.0.0", "True")):
        r = _run_args(shell, tmp_path, text, [], {"RV": rv})
        assert r.returncode == 0 and _last(r) == f"AT {want}", r.stdout + r.stderr
    for junk in JUNK + [""]:
        r = _run_args(shell, tmp_path, text, [], {"RV": junk})
        shown = junk.replace("\n", "?").replace("\uff10", "?")
        assert r.returncode == 1 and _last(r) == ("DIE: the router's release is not a release number (n.n.n): "
                                                  f"'{shown}'. Stopped, nothing changed"), r.stdout + r.stderr


# ------------------------------------------------------------------ before the code (v0.181.365, R2b)

def _enrol_text(script: str, work: Path, given: str = "") -> str:
    t = PS1 if script == "slot" else WS
    a = t.index("        if (@($ReleaseSigners | Where-Object")
    body = t[a:t.index("        $rc = $LASTEXITCODE", a)]
    pre = (S356._fn("Format-Shown") + S356._sums_block()) if script == "slot" else (_ws_fn("Format-Shown") + _ws_block())
    return (HEAD + pre + STUBS
            + "function Invoke-Helper([string[]]$HelperArgs) { Rec ('helper ' + $HelperArgs[0] + ' code=' + $env:CODE); "
              "$global:LASTEXITCODE = 0; if ($HelperArgs[0] -eq 'release') { return $env:RV } }\n"
            + f"$work = '{work}'\n$repoGiven = '{given}'\n$code = 'FNDR-1'\n" + body
            + "[Console]::Out.WriteLine('ENROLLED')\n")


@pytest.mark.parametrize("script", ["slot", "ws"])
def test_the_release_is_read_before_the_code_whatever_certificate_the_router_shows(tmp_path, script):
    """An https router with no -Fingerprint: `health` says nothing then (the certificate is asked about
    at the enrolment), so the check before the code has its own read, as the shell installers'."""
    from tests.client.test_release_source_r4_v361 import Web, cert
    t = PS1 if script == "slot" else WS
    a = t.index("$Helper = @'\n") + len("$Helper = @'\n")
    api = tmp_path / "api.py"
    api.write_text(t[a:t.index("\n'@", a)] + "\n", encoding="utf-8")
    (tmp_path / "web").mkdir()
    web = Web(tmp_path / "web", cert(tmp_path, "router")[0])
    try:
        def ask(cmd, url):
            r = subprocess.run([sys.executable, str(api), cmd], capture_output=True, text=True, timeout=60,
                               stdin=subprocess.DEVNULL, env={**os.environ, "ROUTER": url, "FINGERPRINT": "",
                                                              "OUT": str(tmp_path / "out"), "UNATTENDED": ""})
            assert r.returncode == 0 and not r.stderr, r.stderr
            return r.stdout.strip()
        web.files["/health"] = (200, b'{"version": "0.181.9400"}')
        assert ask("release", web.url) == "0.181.9400" and ask("health", web.url) == ""
        for body in (b"not json", b"[]", b"{}"):
            web.files["/health"] = (200, body)
            assert ask("release", web.url) == ""
    finally:
        web.stop()
    assert ask("release", web.url) == ""                         # nobody answers
    assert [p for p, _ in web.seen] and {p for p, _ in web.seen} == {"/health"}
    assert 'Invoke-Helper @("release")' in t


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("script", ["slot", "ws"])
def test_a_release_that_is_not_signed_stops_before_the_code_is_used(tmp_path, shell, script):
    """The code works once, and the release's own check comes after the enrolment."""
    k, work = Keys(tmp_path), tmp_path / "work"
    work.mkdir()
    sums, sig, tt = tmp_path / "SHA256SUMS", tmp_path / "SHA256SUMS.sig", tmp_path / "tt"
    tt.mkdir()
    data = _signed(WS_BODY)
    sums.write_bytes(data)
    k.sign(data, sig)
    base = {"RV": RV, "SUMS": str(sums), "SIG": str(sig), "SUMS_FAIL": "", "SUMS_AS": "", "SIG_404": "",
            "SIG_FAIL": "", "FOUNDRY_ALLOW_UNVERIFIED": "", "TMP": str(tt), "TEMP": str(tt)}
    bare = _enrol_text(script, work)
    text = _pin(bare, [k.pub])

    def go(t=text, **env):
        r = _run_args(shell, tmp_path, t, [], {**base, **env})
        helped = [x for x in _stubs(r.stdout) if x.startswith("helper ")]
        enrolled = "helper enroll code=FNDR-1" in helped
        assert enrolled == (_last(r) == "ENROLLED") == (r.returncode == 0), r.stdout + r.stderr
        return enrolled, r
    assert go()[0]
    on, r = go(SIG_404="1")
    assert not on and "is not signed" in _last(r)
    on, r = go(SUMS_FAIL="404")                  # still being built
    assert not on and _last(r) == (f"DIE: cannot read v{RV}'s SHA256SUMS (a release's files appear a few minutes "
                                   "after its tag): stopped, nothing changed, the code is not used")
    on, r = go(_pin(bare, [k.other_pub]))
    assert not on and _last(r) == "DIE: " + BAD.format(rv=RV)
    assert not go(_pin(bare, [k.other_pub]), FOUNDRY_ALLOW_UNVERIFIED="1")[0]
    for env in (dict(SIG_404="1"), dict(SUMS_FAIL="404")):                       # by hand, loudly
        on, r = go(FOUNDRY_ALLOW_UNVERIFIED="1", **env)
        assert on, r.stdout
    # no release from the router (the enrolment says why), a fork by hand, no key: nothing is read
    for t, rv in ((text, ""), (_pin(_enrol_text(script, work, "me/fork"), [k.pub]), RV), (bare, RV)):
        on, r = go(t, RV=rv, SUMS_FAIL="404")
        assert on and not [x for x in _stubs(r.stdout) if x.startswith("fetch ")], r.stdout
    assert not _left(tt)


# ------------------------------------------------------------------ the text

def _shared(text: str) -> str:
    a = text.index("# D66: the release key, and the first release that must be signed (v0.181.365).")
    # v0.181.363 (R5b): with the two functions taken out of it (Invoke-Fed, Find-SshKeygen)
    return text[a:text.index("\n}\n", text.index("function Find-SshKeygen {", a)) + 3]


def test_the_constants_and_the_function_are_the_same_text_in_both_scripts():
    assert _shared(PS1) == _shared(WS)
    blk = _shared(PS1)
    assert blk.startswith("# D66: the release key, and the first release that must be signed (v0.181.365). "
                          "It is never taken from the environment.\n" + CONSTS + "function Test-SumsSignature(")
    for t in (PS1, WS):
        assert t.count(CONSTS) == 1 and t.count("$ReleaseSigners =") == 1 and t.count("$SigsFrom =") == 1
        assert t.count("\nfunction Test-SumsSignature(") == 1
    fn = blk[blk.index("function Test-SumsSignature("):]
    # the key list never comes from the environment; ssh-keygen never from PATH
    assert {x.split()[0].rstrip(".,;)") for x in fn.split("$env:")[1:]} == {"FOUNDRY_ALLOW_UNVERIFIED", "ProgramFiles"}
    assert "Get-Command" not in fn and "$env:PATH" not in fn and "$env:Path" not in fn
    assert fn.count(SYSDIR) == 1
    assert fn.index('[Environment]::SystemDirectory + "\\OpenSSH\\ssh-keygen.exe"') \
        < fn.index('$env:ProgramFiles + "\\Git\\usr\\bin\\ssh-keygen.exe"') \
        < fn.index('$env:ProgramFiles + "\\OpenSSH\\ssh-keygen.exe"')
    # the namespace, the principal, the exact bytes on standard input, CreateNew, the signed lines
    assert "-I foundry-release -n foundry-release -s" in fn and "'foundry-release namespaces=\"foundry-release\" '" in fn
    assert "$p.StandardInput.BaseStream.Write($In, 0, $In.Length)" in fn
    assert "[IO.FileMode]::CreateNew" in fn and "-OutFile" not in fn
    assert "$acl.SetAccessRuleProtection($true, $false)" in fn
    assert fn.index("SetAccessRuleProtection") < fn.index("CreateDirectory($tmp, $acl)") < fn.index("& $writeNew $sig")
    assert '"@release  $Release"' in fn and '"@file  SHA256SUMS"' in fn
    blk.encode("ascii")


def test_each_script_checks_the_sums_it_read_outside_the_fetchs_try():
    for t, call in ((PS1, "Test-SumsSignature $Release $raw -Unattended:$Unattended -Read:$script:SumsRead"),
                    (WS, "Test-SumsSignature $Release $raw -Read:$read")):
        fn = t[t.index("\nfunction Get-ReleaseSums("):]
        fn = fn[:fn.index("\n}\n") + 3]
        assert fn.count(call + ")") == 1
        assert fn.index("} catch { $script:SumsText = \"\" }") < fn.index(call)
        # the text parsed is the verified bytes' text
        assert "$script:SumsText = [Text.Encoding]::ASCII.GetString($raw)" in fn[fn.index(call):]
        assert t.index("\nfunction Test-SumsSignature(") < t.index("\nfunction Get-ReleaseSums(")
    # both check the router's release before it goes into a URL
    for t in (PS1, WS):
        assert t.count("$rv -cnotmatch '^[0-9]{1,9}\\.[0-9]{1,9}\\.[0-9]{1,9}\\z') { Die \"the router's release "
                       "is not a release number (n.n.n): '$(Format-Shown $rv)'. Stopped, nothing fetched\" }") == 1


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("script", ["install/slot.ps1", "install/workstation.ps1"])
def test_both_parsers_parse_both_scripts(shell, script):
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                        "$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::"
                        f"ParseFile('{ROOT / script}',[ref]$t,[ref]$e);$e.Count"],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.strip() == "0", r.stdout + r.stderr
    (ROOT / script).read_bytes().decode("ascii")                       # Windows PowerShell 5.1 reads it right


@needs_ps
@needs_kg
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_a_key_pinned_with_no_sigs_from_checks_every_release(tmp_path, shell):
    # code review (v0.181.358): as in the sh installers, a key pinned without $SigsFrom fails
    # closed: the signature is fetched and checked, never skipped
    k = Keys(tmp_path)
    s = Slot(tmp_path, shell, k, sigs_from="")
    data = _signed(SLOT_BODY)
    s.sums.write_bytes(data)
    k.sign(data, s.sig)
    r = s.run(RV)
    S356._ran(r, pins=True)
    assert SIGNED.format(rv=RV) in r.stdout and _sig_fetches(r) == 1
