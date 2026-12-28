"""v0.181.355 (slot upgrade), fix round 1, F12: an unattended run (the slot's self-upgrade) only
upgrades. At the router's copy hand-off point, -Unattended stops the run when the router's release
is not newer than this slot's scripts (bin\\.release), or cannot be read, before anything is
fetched, enrolled or moved. A run by hand is unchanged.

The installer's `if (-not $Matched)` block runs with -File under both PowerShells with stand-ins
for the helper and the downloads (tests/test_installer_v355.py's harness)."""
from __future__ import annotations

import pytest

from tests.test_installer_d62b_v354 import HEAD, PS1, SHELLS, _block, _fn, _stubs, needs_ps
from tests.test_installer_v355 import HASH_STUB, SUMS_STUBS, _last, _params, _run_args, _served_sums

# v0.181.356 (sums): newer, but a release before v0.181.356 publishes no SHA-256 for install/slot.ps1
NOSUM = ("v{rv} publishes no SHA-256 for install/slot.ps1 (releases before v0.181.356): an unattended run "
         "never runs an unchecked installer (run install\\slot.ps1 -Repair by hand)")
DOWNGRADE = ("the router's release v{rv} is not newer than this slot's v{cur}: nothing to upgrade (run "
             "install\\slot.ps1 -Repair by hand to repair it)")


def test_the_check_sits_at_the_hand_off_before_anything_is_fetched():
    blk = _block("    if (-not $Matched) {", "    # ------------------------------------------------------------------------------ 2. enroll")
    at = blk.index("if ($Unattended) {")
    assert blk.index("$rv -cnotmatch '^[0-9]{1,9}\\.[0-9]{1,9}\\.[0-9]{1,9}\\z'") < at < blk.index("Invoke-WebRequest")
    assert 'Join-Path $Root "bin\\.release"' in blk
    assert "([version]$rv.Trim()) -le ([version]$curRelease)" in blk
    assert ('Die "the router\'s release v$rv is not newer than this slot\'s v${curRelease}: nothing to upgrade '
            '(run install\\slot.ps1 -Repair by hand to repair it)"') in blk
    # before the enrolment and step 4 (Foundry, the clients)
    assert PS1.index("    if (-not $Matched) {") < PS1.index("# ------------------------------------------------------------------------------ 2. enroll") \
        < PS1.index('Say "4/8 Foundry v$version"')


def _sums():
    # v0.181.356 (sums): Get-ReleaseSums, Test-PublishedHash, Test-PublishedPins (the stand-in serves
    # SHA256SUMS from SUMS: tests.test_installer_v355.SUMS_STUBS)
    return _block("# v0.181.356 (sums): the router's copy of this installer", "# The pins: install\\pins.env")


def _text(tmp_path):
    blk = _block("    if (-not $Matched) {", "    # ------------------------------------------------------------------------------ 2. enroll")
    new = ("param([string]$Router, [switch]$Repair, [switch]$Unattended, [switch]$Matched, [string]$LanesUser, [string]$Root)\n"
           "[Console]::Out.WriteLine('ROUTERS COPY RAN')\n"
           "exit 7\n")
    stubs = ("function Invoke-Helper([string[]]$HelperArgs) { Rec ('helper ' + ($HelperArgs -join ' ')); $global:LASTEXITCODE = 0; return $env:RV }\n"
             + SUMS_STUBS +
             "    if ($Uri -like '*/install/slot.ps1') { [IO.File]::WriteAllText($OutFile, $env:NEW) } else { [IO.File]::WriteAllText($OutFile, '') } }\n"
             + HASH_STUB +
             f"$work = '{tmp_path}'\n$Router = 'http://10.0.0.2:11435'\n")
    # v0.181.356 (sums): the hand-off checks the copy with these functions
    return _params() + "\n" + HEAD + _fn("Format-Shown") + _sums() + stubs + blk + "[Console]::Out.WriteLine('THIS ONE GOES ON')\n", new


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("cur,rv,stops", [
    ("0.181.355", "0.181.355", "downgrade"),   # the same release
    ("0.181.356", "0.181.355", "downgrade"),   # a downgrade
    ("0.182.0", "0.181.999", "downgrade"),     # compared as numbers, not as text
    # v0.181.356 (sums): the runs that go on name a router from v0.181.356 on (its SHA256SUMS has the
    # copy's line); an older router's copy has no published sum, so an unattended run stops there
    ("0.181.999", "0.181.1000", None),         # newer (as numbers; as text 999 > 1000)
    ("0.181.356", "0.181.357", None),
    (None, "0.181.357", None),                 # no release mark (a run that stopped part way)
    ("garbage", "0.181.357", None),            # a mark that is no release number
    ("0.181.354", "0.181.355", "nosum"),       # newer, but before v0.181.356: no published sum
])
def test_an_unattended_run_only_upgrades(tmp_path, shell, cur, rv, stops):
    root = tmp_path / "Foundry"
    (root / "bin").mkdir(parents=True)
    if cur is not None:
        (root / "bin" / ".release").write_bytes(cur.encode() + b"\r\n")
    text, new = _text(tmp_path)
    args = ["-Repair", "-Unattended", "-LanesUser", "slotlanes", "-Root", str(root)]
    # the copy's line only from v0.181.356 on, as the releases publish it
    published = tuple(int(x) for x in rv.split(".")) >= (0, 181, 356)
    sums = {"SUMS": _served_sums(tmp_path, new, slot=published), "FETCH_FAIL": "", "FOUNDRY_ALLOW_UNVERIFIED": "",
            "FOUNDRY_SETUP_SHA256": ""}
    r = _run_args(shell, tmp_path, text, args, {"RV": rv, "NEW": new, **sums})
    if stops == "downgrade":
        assert r.returncode == 1 and _last(r) == "DIE: " + DOWNGRADE.format(rv=rv, cur=cur), r.stdout + r.stderr
        assert not [x for x in _stubs(r.stdout) if x.startswith("fetch")]          # nothing fetched
        assert "ROUTERS COPY RAN" not in r.stdout and "THIS ONE GOES ON" not in r.stdout
    elif stops == "nosum":
        assert r.returncode == 1 and _last(r) == "DIE: " + NOSUM.format(rv=rv), r.stdout + r.stderr
        assert "ROUTERS COPY RAN" not in r.stdout and "THIS ONE GOES ON" not in r.stdout
    else:
        assert r.returncode == 7 and "ROUTERS COPY RAN" in r.stdout, r.stdout + r.stderr
        assert f"OK: v{rv}'s install/slot.ps1 matches its published SHA-256" in r.stdout
    # by hand: unchanged (the router's copy runs, whatever the slot's release; v0.181.356 (sums):
    # checked against the SHA256SUMS served, or warned for a release before v0.181.356)
    r = _run_args(shell, tmp_path, text, ["-Repair", "-LanesUser", "slotlanes", "-Root", str(root)],
                  {"RV": rv, "NEW": new, **sums})
    assert r.returncode == 7 and "ROUTERS COPY RAN" in r.stdout, r.stdout + r.stderr


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_an_unattended_run_stops_when_the_routers_release_cannot_be_read(tmp_path, shell):
    root = tmp_path / "Foundry"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / ".release").write_text("0.181.354\n", encoding="utf-8")
    text, new = _text(tmp_path)
    r = _run_args(shell, tmp_path, text, ["-Repair", "-Unattended", "-LanesUser", "slotlanes", "-Root", str(root)],
                  {"RV": "", "NEW": new})
    assert r.returncode == 1 and _last(r) == ("DIE: the router's release could not be read: nothing to upgrade "
                                              "(run install\\slot.ps1 -Repair by hand to repair it)"), r.stdout + r.stderr
    # by hand: carries on with this installer, as before
    r = _run_args(shell, tmp_path, text, ["-Repair", "-LanesUser", "slotlanes", "-Root", str(root)],
                  {"RV": "", "NEW": new})
    assert r.returncode == 0 and _last(r) == "THIS ONE GOES ON", r.stdout + r.stderr
    # the router's own copy ($Matched) never checks again
    r = _run_args(shell, tmp_path, text, ["-Repair", "-Unattended", "-Matched", "-LanesUser", "slotlanes", "-Root", str(root)],
                  {"RV": "0.181.354", "NEW": new})
    assert r.returncode == 0 and _last(r) == "THIS ONE GOES ON", r.stdout + r.stderr


# ------------------------------------------------------------------ fix round 2

import hashlib  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

from tests.test_installer_d62b_v354 import _helper  # noqa: E402
from tests.test_installer_v355 import _tls_run  # noqa: E402

CERT = ("the router's certificate (no -Fingerprint, and slot.json names none) needs an answer: run "
        "install\\slot.ps1 -Repair by hand")
HAND = "    # ------------------------------------------------------------------------------ 2. enroll"


def _text2(tmp_path, new=""):
    """The hand-off block with a helper whose exit code (HRC) and answer (RV) come from the
    environment, and downloads that can fail (FETCH_FAIL)."""
    blk = _block("    if (-not $Matched) {", HAND)
    stubs = ("function Invoke-Helper([string[]]$HelperArgs) { Rec ('helper ' + ($HelperArgs -join ' ') + ' unattended=' + [string]$Unattended)\n"
             "    $global:LASTEXITCODE = [int]$env:HRC; return $env:RV }\n"
             + SUMS_STUBS +
             "    if ($Uri -like '*/install/slot.ps1') { [IO.File]::WriteAllText($OutFile, $env:NEW) } else { [IO.File]::WriteAllText($OutFile, '') } }\n"
             + HASH_STUB +
             f"$work = '{tmp_path}'\n$Router = 'https://10.0.0.2:11436'\n")
    return _params() + "\n" + HEAD + _fn("Format-Shown") + _sums() + stubs + blk + "[Console]::Out.WriteLine('THIS ONE GOES ON')\n"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_an_unattended_run_names_the_certificate_when_health_meets_it(tmp_path, shell):
    root = tmp_path / "Foundry"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / ".release").write_text("0.181.354\n", encoding="utf-8")
    text = _text2(tmp_path)
    args = ["-Repair", "-Unattended", "-LanesUser", "slotlanes", "-Root", str(root)]
    r = _run_args(shell, tmp_path, text, args, {"RV": "", "HRC": "11", "NEW": ""})
    assert r.returncode == 1 and _last(r) == "DIE: " + CERT, r.stdout + r.stderr
    assert "could not be read" not in r.stdout
    assert _stubs(r.stdout) == ["helper health unattended=True"]          # nothing fetched
    # any other empty answer: the release could not be read, as before
    r = _run_args(shell, tmp_path, text, args, {"RV": "", "HRC": "0", "NEW": ""})
    assert r.returncode == 1 and _last(r) == ("DIE: the router's release could not be read: nothing to upgrade "
                                              "(run install\\slot.ps1 -Repair by hand to repair it)"), r.stdout + r.stderr


@pytest.mark.parametrize("unattended", ["1", ""])
def test_the_helpers_health_exits_11_only_unattended(tmp_path, unattended):
    """api.py health over https with no fingerprint: unattended, the certificate question is exit
    11 (its SHA-256 on stderr, nothing asked, no request); attended, no release as before (it
    never asks there: the question comes at the enrolment)."""
    api = _helper(tmp_path)
    run = _tls_run(tmp_path, api, "health")
    reqs = tmp_path / "requests.txt"
    env = {**os.environ, "ROUTER": "https://127.0.0.1:9", "FINGERPRINT": "", "OUT": str(tmp_path / "o.json"),
           "PYTHONIOENCODING": "utf-8", "UNATTENDED": unattended}
    r = subprocess.run([sys.executable, "-I", str(run), str(reqs)], input="y\n", capture_output=True, text=True,
                       timeout=60, env=env, cwd=str(tmp_path))
    if unattended:
        assert r.returncode == 11, r.stdout + r.stderr
        assert "X the router's certificate (SHA-256 " in r.stderr and "needs an answer" in r.stderr
        assert not r.stdout.strip() and not reqs.exists()
    else:
        assert r.returncode == 0 and r.stdout == "\n" and not reqs.exists(), r.stdout + r.stderr
    assert "[y/N]" not in r.stderr
    # a fingerprint given (slot.json's): the call goes on either way
    fp = hashlib.sha256(b"cert-bytes").hexdigest().upper()
    env["FINGERPRINT"] = ":".join(fp[i:i + 2] for i in range(0, len(fp), 2))
    r = subprocess.run([sys.executable, "-I", str(run), str(reqs)], capture_output=True, text=True, timeout=60,
                       env=env, cwd=str(tmp_path))
    assert r.returncode == 0 and reqs.exists(), r.stdout + r.stderr


THROWS = ("param([string]$Router, [switch]$Repair, [switch]$Unattended, [switch]$Matched, [string]$LanesUser, [string]$Root)\n"
          "[Console]::Out.WriteLine('ROUTERS COPY RAN')\n"
          "{body}\n"
          "[Console]::Out.WriteLine('ROUTERS COPY ENDED')\n")


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("unattended", [True, False])
@pytest.mark.parametrize("body,why", [
    ("throw 'boom in the routers copy'", "boom in the routers copy"),
    ("$ErrorActionPreference = 'Stop'; Get-Item -LiteralPath 'C:\\no-such-folder-355\\x' | Out-Null",
     "Cannot find path"),
])
def test_an_error_in_the_routers_copy_stops_the_run(tmp_path, shell, unattended, body, why):
    """An error that ends the router's copy is this run's stop (exit 1, a Die line naming it),
    never a fall back to this installer (which would repair again and exit 0)."""
    root = tmp_path / "Foundry"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / ".release").write_text("0.181.354\n", encoding="utf-8")
    text = _text2(tmp_path)
    args = ["-Repair", "-LanesUser", "slotlanes", "-Root", str(root)] + (["-Unattended"] if unattended else [])
    # v0.181.356 (sums): a router at v0.181.356 whose SHA256SUMS has the copy's line (an unattended
    # run never runs a copy with no published sum)
    new = THROWS.format(body=body)
    r = _run_args(shell, tmp_path, text, args, {"RV": "0.181.356", "HRC": "0", "NEW": new,
                                                 "SUMS": _served_sums(tmp_path, new), "FETCH_FAIL": ""})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "OK: v0.181.356's install/slot.ps1 matches its published SHA-256" in r.stdout
    assert "ROUTERS COPY RAN" in r.stdout and "ROUTERS COPY ENDED" not in r.stdout
    assert _last(r).startswith("DIE: the router's installer v0.181.356 stopped with an error: ") and why in _last(r), r.stdout
    assert "THIS ONE GOES ON" not in r.stdout and "carrying on with this one" not in r.stdout
    # its message on one line, printable only
    assert len(_last(r)) <= len("DIE: the router's installer v0.181.356 stopped with an error: ") + 300


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_routers_copy_exit_code_is_this_runs_and_a_failed_fetch_carries_on(tmp_path, shell):
    root = tmp_path / "Foundry"
    (root / "bin").mkdir(parents=True)
    text = _text2(tmp_path)
    args = ["-Repair", "-LanesUser", "slotlanes", "-Root", str(root)]
    for body, rc in (("exit 0", 0), ("exit 1", 1), ("exit 7", 7)):
        r = _run_args(shell, tmp_path, text, args, {"RV": "0.181.355", "HRC": "0", "NEW": THROWS.format(body=body)})
        assert r.returncode == rc and "ROUTERS COPY RAN" in r.stdout, (body, r.stdout + r.stderr)
        assert "THIS ONE GOES ON" not in r.stdout and "DIE:" not in r.stdout
    # the fetch fails (by hand): this installer carries on, as before
    r = _run_args(shell, tmp_path, text, args, {"RV": "0.181.355", "HRC": "0", "NEW": "", "FETCH_FAIL": "no route"})
    assert r.returncode == 0 and _last(r) == "THIS ONE GOES ON", r.stdout + r.stderr
    assert "WARN: could not fetch the router's installer v0.181.355 (no route): carrying on with this one" in r.stdout
    # the same installer (its hash): nothing runs, this one goes on
    blk = _text2(tmp_path).replace("[pscustomobject]@{ Hash = $Path }", "[pscustomobject]@{ Hash = 'same' }")
    r = _run_args(shell, tmp_path, blk, args, {"RV": "0.181.355", "HRC": "0", "NEW": THROWS.format(body="exit 9")})
    assert r.returncode == 0 and _last(r) == "THIS ONE GOES ON" and "ROUTERS COPY RAN" not in r.stdout


def test_the_routers_copy_runs_outside_the_fetchs_try():
    blk = _block("    if (-not $Matched) {", HAND)
    fetch = blk[blk.index("            try {\n                Invoke-WebRequest"):]
    catch = fetch.index("} catch { Warn \"could not fetch the router's installer")
    assert "& $new @params" not in fetch[:catch]
    run = fetch[fetch.index("if ($runNew) {"):]
    assert run.index("try {\n                    & $new @params") < run.index("} catch {") < run.index(
        'Die "the router\'s installer v$rv stopped with an error: $why"') < run.index("exit $newRc")
    # health's exit 11 is read right after it, before the release check
    h = blk.index('$rv = [string](Invoke-Helper @("health"))')
    assert h < blk.index('if ($Unattended -and $LASTEXITCODE -eq 11) { Die "' + CERT + '" }') \
        < blk.index("$rv -cnotmatch '^[0-9]{1,9}\\.[0-9]{1,9}\\.[0-9]{1,9}\\z'")
