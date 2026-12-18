"""v0.181.351: Windows slot hardening, the slot's own scripts (contrib/studio-slot/windows).

Through the entry points, under Git bash with stand-ins (never a real account check, PowerShell
reset, slot-proc or Studio on this PC):
- foundry-slot status prints `lanes-account: <name> <verdict>` (account-check.ps1's one line:
  standard, admin: <group> or unknown: <reason>) before the Studio, scripts and idle/busy lines;
  anything else the check answers is unknown; a CR or control character fakes no line;
- slot-secrets picks its key and folder by who runs it: the lanes account its lanes key and the
  secrets folder beside the root (<root>/../secrets: C:/Foundry/secrets; review: derived from the
  root, as the admin's is), any other account (the admin) the slot key and <root>/admin-secrets
  (a folder it never makes); --verify reads the same folder's manifest;
- review: foundry-slot reseed refuses a state folder that is a link (a real junction in
  tmp_path), changing nothing;
- the admin's doctor never runs the game copy's push tools, also with no lanes account;
- the MCP wrappers run python with -P and PYTHONSAFEPATH from the slot's folder;
- the slot lock is touched while a reseed holds it (a lock untouched for 15 minutes counts as
  left by a holder that died);
- studio-reset.ps1 never takes back (owner, ACL) nor clears the attributes of a file with more
  than one name (a real hard link in tmp_path; pwsh and Windows PowerShell 5.1; its ACL helpers
  replaced: no ACL change on this PC).

ASSUMED INTERFACE: account-check.ps1 (written by install/slot.ps1's agent) is
`account-check.ps1 -User <name>`, one line on stdout, exit 0 (`standard`), 3 (`admin: <group>`)
or 4 (`unknown: <reason>`). foundry-slot runs it from <bin> (FOUNDRY_SLOT_BIN) with
FOUNDRY_POWERSHELL (default Windows PowerShell by its full path).
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.client.test_windows_foundry_slot_w3a_v346 import (  # noqa: F401 (fixtures)
    BASH, ROOT, WIN_DIR, _as_lanes, _lines, _me, _posix, _write, needs_bash, relay, slot)
from tests.client.test_windows_w4_v349 import w4  # noqa: F401 (fixture)


# ------------------------------------------------------------------ status: the lanes account

def _check(w4, tmp_path):
    """A stand-in account-check.ps1 in the slot's bin (never run: the stand-in PowerShell
    answers for it) and the stand-in PowerShell: it logs its arguments and prints FAKE_CHECK
    (printf %b), exit FAKE_CHECK_RC."""
    _write(w4["bin"] / "account-check.ps1", "# stand-in: never run\n")
    lg = _posix(tmp_path / "logs")
    ps = _write(tmp_path / "fakeps", f'''#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{lg}/ps.log"
printf '%b' "${{FAKE_CHECK-standard\\r\\n}}"
exit ${{FAKE_CHECK_RC:-0}}
''')
    return {"FOUNDRY_POWERSHELL": _posix(ps)}


def _lanes_line(r):
    got = [x for x in r.stdout.replace("\r\n", "\n").split("\n") if x.startswith("lanes-account:")]
    assert len(got) == 1, r.stdout
    return got[0]


@needs_bash
def test_status_names_the_lanes_account_checked_before_studio_and_idle(w4, tmp_path):
    env = _check(w4, tmp_path)
    (w4["bin"] / ".release").write_bytes(b"0.181.351\r\n")
    r = w4["run"]("status", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = r.stdout.splitlines()
    assert lines[2] == "lanes-account: slotlanes standard", lines
    i = lines.index("lanes-account: slotlanes standard")
    assert i < min(n for n, x in enumerate(lines) if x.startswith(("studio:", "scripts:")))
    assert lines[-1] == "idle" and i < len(lines) - 1
    # account-check.ps1 by its full path in the slot's bin, Windows PowerShell's own options
    got = w4["log"]("ps.log")
    assert got == ["-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                   f"{_posix(w4['bin'])}/account-check.ps1 -User slotlanes"], got
    # busy: still before the busy line
    r = w4["run"]("status", FAKE_BUSY="0", **env)
    lines = r.stdout.splitlines()
    assert lines[-1].startswith("busy: ") and "lanes-account: slotlanes standard" in lines[:-1]


@needs_bash
@pytest.mark.parametrize("out,rc,want", [
    ("standard\r\n", 0, "standard"),
    ("admin: Administrators\r\n", 3, "admin: Administrators"),
    ("admin: Backup Operators\n", 3, "admin: Backup Operators"),
    ("unknown: Administrators holds Everyone\r\n", 4, "unknown: Administrators holds Everyone"),
    ("unknown: disabled\n", 4, "unknown: disabled"),
    # what the check answers out of its contract is unknown, never standard
    ("standard\n", 3, "unknown: account-check.ps1 answered rc 3 with 1 line(s): standard"),
    ("admin: Administrators\n", 0,
     "unknown: account-check.ps1 answered rc 0 with 1 line(s): admin: Administrators"),
    ("standard\nstandard\n", 0, "unknown: account-check.ps1 answered rc 0 with 2 line(s): standard"),
    ("", 0, "unknown: account-check.ps1 answered rc 0 with 0 line(s)"),
    ("Standard\n", 0, "unknown: account-check.ps1 answered rc 0 with 1 line(s): Standard"),
    ("standard\n", 1, "unknown: account-check.ps1 answered rc 1 with 1 line(s): standard"),
    ("", 124, "unknown: account-check.ps1 did not answer in 30 s"),
])
def test_the_lanes_line_is_the_checks_own_line_or_unknown(w4, tmp_path, out, rc, want):
    env = _check(w4, tmp_path)
    r = w4["run"]("status", FAKE_CHECK=out.replace("\r", "\\r").replace("\n", "\\n"),
                  FAKE_CHECK_RC=str(rc), **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _lanes_line(r) == f"lanes-account: slotlanes {want}"


@needs_bash
def test_a_cr_or_control_character_in_the_checks_answer_fakes_no_line(w4, tmp_path):
    env = _check(w4, tmp_path)
    (w4["bin"] / ".release").write_bytes(b"0.181.351\r\n")
    r = w4["run"]("status", FAKE_CHECK=r"admin: Adm\rscripts: v9.9.9\x1bz\r\n",
                  FAKE_CHECK_RC="3", **env)
    raw = r.stdout.replace("\r\n", "\n")
    assert "\r" not in raw and "\x1b" not in raw
    assert [x for x in raw.split("\n") if x.startswith("scripts:")] == ["scripts: v0.181.351"]
    assert _lanes_line(r) == "lanes-account: slotlanes admin: Admscripts: v9.9.9 z"
    # a second line in the answer is never a line of status, and the verdict is unknown
    r = w4["run"]("status", FAKE_CHECK=r"standard\nidle\n", FAKE_CHECK_RC="0", **env)
    lines = r.stdout.replace("\r\n", "\n").split("\n")
    assert lines.count("idle") == 1 and lines[-2] == "idle"
    assert _lanes_line(r).startswith("lanes-account: slotlanes unknown: ")


@needs_bash
def test_no_check_script_or_no_lanes_account_is_unknown_and_runs_nothing(w4, tmp_path):
    env = _check(w4, tmp_path)
    (w4["bin"] / "account-check.ps1").unlink()
    r = w4["run"]("status", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _lanes_line(r) == ("lanes-account: slotlanes unknown: no account-check.ps1 "
                              "(run install\\slot.ps1 again)")
    assert w4["log"]("ps.log") == []
    _write(w4["bin"] / "account-check.ps1", "# stand-in\n")
    _as_lanes(w4["root"], "")
    r = w4["run"]("status", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _lanes_line(r) == "lanes-account: - unknown: no lanes account"
    assert w4["log"]("ps.log") == []
    # a name an account cannot have (a leading dot, too long) is never handed to the check
    for bad in (".lanes", "a" * 21):
        _as_lanes(w4["root"], bad)
        r = w4["run"]("status", **env)
        assert _lanes_line(r) == f"lanes-account: {bad} unknown: not a local account name"
    assert w4["log"]("ps.log") == []


def test_the_status_line_comes_before_the_studio_line_in_the_script():
    fs = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    st = fs[fs.index("\nstatus)\n"):]
    assert st.index("lanes_account") < st.index('"$PROC" started') < st.index("busy_reason")
    assert 'chk="$BIN/account-check.ps1"' in fs
    assert "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe" in fs
    assert "timeout 30" in fs[fs.index("lanes_account() {"):]


# ------------------------------------------------------------------ slot-secrets: key and folder

def _secrets_env(root, fakepy, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FOUNDRY_", "SLOT_"))}
    return {**env, "FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_DIR": "C:/f",
            "FOUNDRY_PY": _posix(fakepy), **extra}


@needs_bash
def test_slot_secrets_picks_its_key_and_folder_by_who_runs_it(tmp_path):
    root = tmp_path / "slot"
    root.mkdir()
    out = tmp_path / "py.out"
    fakepy = _write(tmp_path / "fakepy", f'''#!/usr/bin/env bash
for a in "$@"; do case "$a" in */slot-secrets.py)
    echo "KEY=$FOUNDRY_SLOT_KEY_FILE DIR=$FOUNDRY_SECRETS_DIR" >> "{_posix(out)}" ;;
esac; done
exit 0
''')
    base = "FOUNDRY_SLOT=w\nSLOT_PROJECT=crash\nFOUNDRY_PROJECT=crash\nFOUNDRY_URL=http://10.0.0.2:11435\n"

    def run(*args, **extra):
        r = subprocess.run([BASH, str(WIN_DIR / "slot-secrets"), *args], capture_output=True,
                           text=True, env=_secrets_env(root, fakepy, **extra), timeout=60)
        got = out.read_text(encoding="utf-8").splitlines() if out.exists() else []
        out.unlink(missing_ok=True)
        return r, got
    (root / "slot-key.txt").write_text("stand-in\n", encoding="utf-8")
    # another account (the admin): the slot key and the admin-only folder, which it never makes
    _write(root / "slot.env", base + "LANES_USER=someoneelse\n")
    r, got = run()
    assert r.returncode == 2 and "admin-secrets for the admin" in r.stderr and got == []
    assert not (root / "admin-secrets").exists()
    (root / "admin-secrets").mkdir()
    r, got = run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert got == [f"KEY={_posix(root)}/slot-key.txt DIR={_posix(root)}/admin-secrets"]
    # the lanes account: its lanes key (never the slot key, which it cannot read) and the
    # secrets folder beside the root (C:/Foundry/secrets on a slot), where its client reads them
    _write(root / "slot.env", base + f"LANES_USER={_me().upper()}\n")      # any case
    r, got = run()
    assert r.returncode == 2 and "lanes-key.txt for the lanes account" in r.stderr and got == []
    (root / "lanes-key.txt").write_text("stand-in\n", encoding="utf-8")
    r, got = run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert got == [f"KEY={_posix(root)}/lanes-key.txt DIR={_posix(tmp_path)}/secrets"]
    assert f"{_posix(tmp_path)}/secrets" == f"{_posix(root.parent)}/secrets"
    # what tests give wins, unchecked
    r, got = run(FOUNDRY_SLOT_KEY_FILE="C:/k.txt", FOUNDRY_SECRETS_DIR="C:/s")
    assert r.returncode == 0 and got == ["KEY=C:/k.txt DIR=C:/s"]
    # no lanes account named: the admin's
    _write(root / "slot.env", base)
    r, got = run()
    assert got == [f"KEY={_posix(root)}/slot-key.txt DIR={_posix(root)}/admin-secrets"]
    # a LANES_USER that is no account name stops it
    _write(root / "slot.env", base + "LANES_USER=a;b\n")
    r, got = run()
    assert r.returncode == 2 and "LANES_USER is not an account name" in r.stderr and got == []


@needs_bash
def test_the_admins_verify_reads_its_own_folders_manifest(tmp_path):
    root = tmp_path / "slot"
    (root / "admin-secrets").mkdir(parents=True)
    _write(root / "slot.env", "FOUNDRY_SLOT=w\nSLOT_PROJECT=crash\nFOUNDRY_PROJECT=crash\n"
                              "FOUNDRY_URL=http://10.0.0.2:11435\nLANES_USER=someoneelse\n")
    home = tmp_path / "home"
    cfg = home / ".config" / "foundry-slot"
    cfg.mkdir(parents=True)
    (cfg / ".last-pull.json").write_text(json.dumps({"project": "crash"}), encoding="utf-8")
    _write(cfg / "slot.env", "STUDIO_OPEN='roblox-studio:1+placeId:333'\n")
    env = _secrets_env(root, Path(sys.executable), USERPROFILE=str(home), HOME=_posix(home))

    def verify():
        return subprocess.run([BASH, str(WIN_DIR / "slot-secrets"), "--verify"],
                              capture_output=True, text=True, env=env, timeout=60)
    r = verify()
    assert r.returncode == 5 and "were not pulled" in r.stderr
    (root / "admin-secrets" / ".slot-secrets.json").write_text(
        json.dumps({"project": "crash", "etag": "x"}), encoding="utf-8")
    r = verify()
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_linux_slot_secrets_py_is_unchanged_by_this_release():
    py = (ROOT / "contrib" / "studio-slot" / "slot-secrets.py").read_text(encoding="utf-8")
    assert "admin-secrets" not in py and "lanes-key" not in py and "LANES_USER" not in py


# ------------------------------------------------------------------ the doctor's push

@needs_bash
def test_the_admins_doctor_never_pushes_without_a_lanes_account(slot):
    root, log = slot["root"], slot["log"]
    (root / "work" / "Crash" / ".git").mkdir(parents=True)
    _as_lanes(root, "")
    for extra in ((), ("--push",)):
        r = slot["run"]("doctor", "--project", "crash", "--place-id", "333", "--roblox-user", "42",
                        "--sync", "mcp_push", *extra)
        assert r.returncode == 1, r.stdout + r.stderr
        push = [x for x in _lines(r) if x.startswith(("ok push", "FAIL push", "ok sync", "FAIL sync"))]
        assert push == ["FAIL push: slot.env names no lanes account (LANES_USER): push-check runs "
                        "as it, never as the admin; run install\\slot.ps1 -LanesUser <account> on "
                        "this slot (D60)"], _lines(r)
        assert not log("push.log")
    # the other checks still run (the relay, Studio, the MCP, the place, HTTP, the account)
    assert "ok studio: running" in _lines(r) and "ok account: Studio is signed in as Roblox user 42" \
        in _lines(r)


# ------------------------------------------------------------------ the reseed's state folder

@needs_bash
@pytest.mark.skipif(not sys.platform.startswith("win"), reason="a junction: Windows only")
def test_the_reseed_refuses_a_state_folder_that_is_a_link(slot, tmp_path):
    """Review: the lanes account could empty state/ and make it a junction to another folder; the
    elevated reseed would then write its mark there. A real junction in tmp_path (mklink /J: no
    ACL change); the reseed stops before the lock, the mirror, the mark or slot.env change."""
    root, log = slot["root"], slot["log"]
    good = (root / "slot.env").read_text(encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (root / "state").rmdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "state"), str(elsewhere)], check=True,
                   capture_output=True)
    try:
        r = slot["run"]("reseed", "--project", "other", "--game", "Other")
        assert r.returncode == 1, r.stdout + r.stderr
        assert "/state is a link (junction or symbolic link): remove it, then run install\\slot.ps1" in r.stderr
        assert not list(elsewhere.iterdir())                       # no mark written through it
        assert (root / "slot.env").read_text(encoding="utf-8") == good
        assert not (root / "Other.git").exists() and not (root / ".slot.lock.d").exists()
        assert not log("client.log") and not log("secrets.log")
    finally:
        os.rmdir(root / "state")                                   # the junction itself
    (root / "state").mkdir()
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (root / "state" / ".reseeded").exists()


def test_the_reseed_checks_the_link_before_it_uses_the_state_folder():
    fs = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    rs = fs[fs.index("reseed() {"):]
    assert rs.index('[ ! -L "$ROOT/state" ] || die') < rs.index('[ -d "$ROOT/state" ] || die') < \
        rs.index("take_lock") < rs.index('rm -f "$ROOT/state/.reseeded"')


def test_slot_secrets_derives_both_folders_from_the_root():
    t = (WIN_DIR / "slot-secrets").read_text(encoding="utf-8")
    assert 'sec_dir="$(dirname "$ROOT")/secrets"; who="the lanes account"' in t
    assert 'sec_dir="$ROOT/admin-secrets"; who="the admin"' in t
    assert 'sec_dir="C:/Foundry/secrets"' not in t


# ------------------------------------------------------------------ the MCP wrappers

@needs_bash
@pytest.mark.parametrize("wrapper,kind", [("robloxstudio-mcp", "community"),
                                          ("studio-mcp-official", "official")])
def test_the_mcp_wrappers_never_run_from_the_current_folder(tmp_path, wrapper, kind):
    lg = tmp_path / "py.log"
    fakepy = _write(tmp_path / "fakepy", f'''#!/usr/bin/env bash
echo "PWD=$(pwd) SAFE=${{PYTHONSAFEPATH-}} PP=${{PYTHONPATH-}} ARGS=$*" >> "{_posix(lg)}"
''')
    game = tmp_path / "game"                    # where Kilo started it: a json.py there
    game.mkdir()
    _write(game / "json.py", "raise SystemExit('imported from the current folder')\n")
    slot_root = tmp_path / "slotroot"
    slot_root.mkdir()
    env = {**os.environ, "FOUNDRY_DIR": "C:/f", "FOUNDRY_PY": _posix(fakepy),
           "FOUNDRY_SLOT_ROOT": _posix(slot_root)}
    r = subprocess.run([BASH, str(WIN_DIR / wrapper)], cwd=game, capture_output=True, text=True,
                       env=env, timeout=60, input="")
    assert r.returncode == 0, r.stdout + r.stderr
    got = lg.read_text(encoding="utf-8").splitlines()
    lg.unlink()
    assert len(got) == 1, got
    assert re.search(r"PWD=\S*/slotroot SAFE=1 PP=C:/f ARGS=-P -m foundry_client\.mcp_relay "
                     rf"connect {kind}$", got[0]), got
    # no slot folder: the root of the drive, never the folder it was started in
    r = subprocess.run([BASH, str(WIN_DIR / wrapper)], cwd=game, capture_output=True, text=True,
                       env={**env, "FOUNDRY_SLOT_ROOT": _posix(tmp_path / "none")}, timeout=60,
                       input="")
    got = lg.read_text(encoding="utf-8").splitlines()
    assert len(got) == 1 and got[0].startswith("PWD=/ SAFE=1 "), got


# ------------------------------------------------------------------ the slot lock (B-19)

def _ageing_reset(slot, tmp_path):
    """reseed --signout with a stand-in PowerShell for the reset: it ages the slot lock's folder
    by an hour, waits 4 s and writes the folder's age (s) to logs/age.txt."""
    root = slot["root"]
    _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8") + "STUDIO_USER=slotstudio\n")
    lg = _posix(tmp_path / "logs")
    d = _posix(root / ".slot.lock.d")
    # v0.181.353 (D62): the reseed then runs account-setup.ps1 -IfDue (nothing due here)
    # v0.181.354 (D62): a new mirror's permissions go to the fixture's stand-in
    ps = _write(tmp_path / "fakeps-age", f'''#!/usr/bin/env bash
case "$*" in *" -Mirror "*|*" -WriteSlotKey"*|*" -PlaceOnly"*) exec bash "$FAKE_PS_BASE" "$@" ;; esac
case "$*" in *account-setup.ps1*) echo "account-setup: nothing due"; exit 0 ;; esac
IFS= read -r line
touch -d '1 hour ago' "{d}"
sleep 4
echo $(( $(date +%s) - $(stat -c %Y "{d}") )) > "{lg}/age.txt"
echo "studio-reset: signed out"
''')
    return {"FOUNDRY_POWERSHELL": _posix(ps), "FOUNDRY_STUDIO_RESET": _posix(WIN_DIR / "studio-reset.ps1"),
            "FOUNDRY_ACCOUNT_SETUP": _posix(WIN_DIR / "account-setup.ps1")}


@needs_bash
def test_the_slot_lock_is_touched_while_a_reseed_holds_it(slot, tmp_path):
    env = _ageing_reset(slot, tmp_path)
    age = tmp_path / "logs" / "age.txt"
    t0 = time.monotonic()
    r = slot["run"]("reseed", "--project", "other", "--signout", _input="Abcd-Efgh-2345-Jkmn-Pqrs\n0123456789abcdef\n-\n",
                    FOUNDRY_SLOT_LOCK_BEAT="1", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert int(age.read_text(encoding="utf-8")) <= 3        # touched while held
    assert not (slot["root"] / ".slot.lock.d").exists()     # given back
    # the touch is what kept it fresh: a beat longer than the hold leaves it an hour old
    age.unlink()
    r = slot["run"]("reseed", "--project", "other", "--signout", _input="Abcd-Efgh-2345-Jkmn-Pqrs\n0123456789abcdef\n-\n",
                    FOUNDRY_SLOT_LOCK_BEAT="30", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert int(age.read_text(encoding="utf-8")) >= 3000
    # the background touch never holds the caller's output open (an ssh would wait for it)
    assert time.monotonic() - t0 < 60


def test_the_lock_touch_is_in_the_script():
    fs = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    take = fs[fs.index("take_lock() {"):fs.index("reseed() {")]
    assert 'lock_beat "$key" </dev/null >/dev/null 2>&1 &' in take
    assert take.index("lock_beat") < take.index("trap 'kill \"$LOCK_BEAT\"")
    beat = fs[fs.index("lock_beat() {"):fs.index("take_lock() {")]
    assert 'touch -c "$LOCK_DIR"' in beat and 'kill -0 "$parent"' in beat


# ------------------------------------------------------------------ studio-reset.ps1 (B-08)

PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]
needs_ps = pytest.mark.skipif(not SHELLS, reason="no PowerShell")
HEAD = ("$ErrorActionPreference = 'Stop'\n"
        "function Say([string]$t) { [Console]::Out.WriteLine(\"studio-reset: $t\") }\n"
        "function Fail([string]$t) { [Console]::Out.WriteLine(\"studio-reset: FAIL $t\"); exit 1 }\n")
# never an ACL change on this PC: the native tools the take-back runs are replaced (recorded,
# never run), after the script's own definitions
NO_NATIVE = ("\n$global:native = @()\n"
             "function Invoke-Native([string]$Exe, [string[]]$A) { $global:native += $Exe; "
             "throw \"no native tool in a test: $Exe\" }\n")


def _reset_funcs():
    s = (WIN_DIR / "studio-reset.ps1").read_text(encoding="utf-8")
    links = s[s.index("# v0.181.351 (B-08): how many names"):s.index("# the new password: one line")]
    # v0.181.353 (D62): the removal of one name of a file with several (FoundryResetProfiles)
    names = s[s.index("# v0.181.353 (D62): the system calls the fresh profiles need"):
              s.index("function Test-Link")]
    return s, HEAD + links + names + s[s.index("function Test-Link"):
                                       s.index("# 1. no sign-in, no ssh")] + NO_NATIVE


def _hardlink(a: Path, b: Path):
    try:
        os.link(a, b)
    except OSError as e:
        pytest.skip(f"no hard link here: {e}")


def _ps(shell, script: Path):
    return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-File", str(script)], capture_output=True, text=True, timeout=180)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_link_count_is_read_without_following_a_link(tmp_path, shell):
    _, funcs = _reset_funcs()
    a = tmp_path / "a.txt"
    a.write_text("x", encoding="utf-8")
    one = tmp_path / "one.txt"
    one.write_text("x", encoding="utf-8")
    _hardlink(a, tmp_path / "b.txt")
    (tmp_path / "dir").mkdir()
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / "j"), str(tmp_path / "dir")],
                       capture_output=True, text=True)
    script = tmp_path / "t.ps1"
    script.write_text(funcs + "".join(
        f"Say ('{n} ' + (Get-LinkCount (Long '{tmp_path / n}')) + ' ' + (Test-OneName (Long '{tmp_path / n}')))\n"
        for n in ("a.txt", "b.txt", "one.txt", "dir", "none.txt") + (("j",) if r.returncode == 0 else ())),
        encoding="utf-8")
    p = _ps(shell, script)
    assert p.returncode == 0, p.stdout + p.stderr
    out = p.stdout.splitlines()
    assert "studio-reset: a.txt 2 False" in out and "studio-reset: b.txt 2 False" in out
    assert "studio-reset: one.txt 1 True" in out and "studio-reset: dir 1 True" in out
    assert "studio-reset: none.txt -1 False" in out
    if r.returncode == 0:
        assert "studio-reset: j 1 True" in out          # the junction itself, not its target


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_file_with_another_name_is_never_taken_back(tmp_path, shell):
    """Remove-One on a hard link whose removal fails (a handle open without delete sharing):
    the file itself is never taken back (its owner and ACL are the other name's too). v0.181.353
    (D62, security B2): its folder (one name) is taken back once, then that name goes on its
    own and the other name stays as it was."""
    _, funcs = _reset_funcs()
    a = tmp_path / "held.txt"
    a.write_text("keep", encoding="utf-8")
    other = tmp_path / "system-file.txt"
    _hardlink(a, other)
    script = tmp_path / "t.ps1"
    script.write_text(
        funcs + f"$h = [IO.File]::Open('{a}', 'Open', 'Read', 'None')\n"
        "$global:took = @()\n"
        "function Open-ForAdmin([string]$p) { $global:took += $p; $h.Close() }\n"
        f"try {{ Remove-One (New-Object IO.FileInfo (Long '{a}')); Say 'removed' }}\n"
        "catch { Say ('stopped: ' + $_.Exception.Message) }\n"
        "Say ('took back ' + $global:took.Count + ', native ' + $global:native.Count)\n"
        "foreach ($t in $global:took) { Say ('took ' + $t) }\n"
        "$h.Close()\n", encoding="utf-8")
    p = _ps(shell, script)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "studio-reset: removed" in p.stdout and "studio-reset: took back 1, native 0" in p.stdout, p.stdout
    took = [x[len("studio-reset: took "):] for x in p.stdout.splitlines()
            if x.startswith("studio-reset: took ") and not x.startswith("studio-reset: took back")]
    assert [t.replace("\\\\?\\", "").rstrip("\\").lower() for t in took] == [str(tmp_path).lower()], p.stdout
    assert not a.exists() and other.read_text(encoding="utf-8") == "keep"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_read_only_file_with_another_name_keeps_its_attributes(tmp_path, shell):
    """Its attributes are the other name's too: never cleared. v0.181.353 (D62): that name goes
    on its own (the read-only attribute ignored by the removal, not changed), nothing taken back."""
    _, funcs = _reset_funcs()
    a = tmp_path / "ro.txt"
    a.write_text("keep", encoding="utf-8")
    other = tmp_path / "system-file.txt"
    _hardlink(a, other)
    os.chmod(a, stat.S_IREAD)
    try:
        script = tmp_path / "t.ps1"
        script.write_text(
            funcs + "$global:took = @()\n"
            "function Open-ForAdmin([string]$p) { $global:took += $p }\n"
            f"try {{ Remove-One (New-Object IO.FileInfo (Long '{a}')); Say 'removed' }}\n"
            "catch { Say ('stopped: ' + $_.Exception.Message) }\n"
            "Say ('took back ' + $global:took.Count)\n", encoding="utf-8")
        p = _ps(shell, script)
        assert p.returncode == 0, p.stdout + p.stderr
        # v0.181.353 (D62): that name goes on its own (read-only ignored, never cleared)
        assert "studio-reset: removed" in p.stdout and "studio-reset: took back 0" in p.stdout, p.stdout
        assert os.stat(other).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
        assert not a.exists() and other.read_text(encoding="utf-8") == "keep"
    finally:
        for x in (a, other):               # the other name holds the read-only file now
            if x.exists():
                os.chmod(x, stat.S_IWRITE | stat.S_IREAD)


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_name_that_goes_as_it_is_is_removed_and_the_other_stays(tmp_path, shell):
    _, funcs = _reset_funcs()
    d = tmp_path / "LocalStorage"
    d.mkdir()
    a = d / "cookies.dat"
    a.write_text("keep", encoding="utf-8")
    other = tmp_path / "elsewhere.dat"
    _hardlink(a, other)
    script = tmp_path / "t.ps1"
    script.write_text(funcs + "$global:took = @()\n"
                      "function Open-ForAdmin([string]$p) { $global:took += $p }\n"
                      f"Remove-Tree (New-Object IO.DirectoryInfo (Long '{d}'))\n"
                      "Say ('took back ' + $global:took.Count)\n", encoding="utf-8")
    p = _ps(shell, script)
    assert p.returncode == 0 and "studio-reset: took back 0" in p.stdout, p.stdout + p.stderr
    assert not d.exists() and other.read_text(encoding="utf-8") == "keep"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_take_back_itself_refuses_a_file_with_another_name(tmp_path, shell):
    """The script's own Open-ForAdmin (icacls replaced by a recorder that throws): a hard link
    is refused before any native tool runs."""
    _, funcs = _reset_funcs()
    a = tmp_path / "a.txt"
    a.write_text("x", encoding="utf-8")
    _hardlink(a, tmp_path / "b.txt")
    script = tmp_path / "t.ps1"
    script.write_text(funcs + f"try {{ Open-ForAdmin (Long '{a}'); Say 'taken back' }}\n"
                      "catch { Say ('refused: ' + $_.Exception.Message) }\n"
                      "Say ('native ' + $global:native.Count)\n", encoding="utf-8")
    p = _ps(shell, script)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "studio-reset: native 0" in p.stdout and "not taken back; remove it by hand" in p.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_deny_walk_stops_at_a_file_with_another_name(tmp_path, shell):
    """Assert-NoLinks (before step 5's inherited deny): a hard link in the lane store stops it."""
    _, funcs = _reset_funcs()
    lanes = tmp_path / "lanes"
    (lanes / "crash").mkdir(parents=True)
    (lanes / "crash" / "plain.txt").write_text("x", encoding="utf-8")
    script = tmp_path / "t.ps1"
    script.write_text(funcs + f"Assert-NoLinks '{lanes}'\nSay 'no links'\n", encoding="utf-8")
    p = _ps(shell, script)
    assert p.returncode == 0 and "studio-reset: no links" in p.stdout, p.stdout + p.stderr
    other = tmp_path / "system-file.txt"
    other.write_text("x", encoding="utf-8")
    _hardlink(other, lanes / "crash" / "linked.txt")
    p = _ps(shell, script)
    assert p.returncode == 1 and "linked.txt has 2 names (hard links)" in p.stdout, p.stdout + p.stderr


def test_the_reset_checks_names_before_every_owner_or_acl_change():
    s = (WIN_DIR / "studio-reset.ps1").read_text(encoding="utf-8")
    take = s[s.index("function Open-ForAdmin"):s.index("function Get-Children")]
    assert take.index("Test-OneName $p") < take.index('"/setowner"')
    one = s[s.index("function Remove-One"):s.index("function Remove-Tree")]
    assert one.index("$one = Test-OneName") < one.index("ReadOnly") < one.index("Open-ForAdmin $i.FullName")
    assert "if (-not $one) { throw" in one
    # v0.181.353 (D62): a file with another name: only its folder is ever taken back
    multi = one[one.index("if (-not $one -and $i -isnot [IO.DirectoryInfo]) {"):one.index("for ($n = 0;")]
    assert "Open-ForAdmin $up" in multi and "Open-ForAdmin $i" not in multi
    assert "$up = $i.Directory.FullName" in multi and "Attributes" not in multi
    # the lock folder: what is in it is checked before its permissions change
    lock = s[s.index("$lockPath = Join-Path"):s.index("$lockFile = $null")]
    assert lock.index("Test-OneName $c.FullName") < lock.index("icacls.exe $lockDir")
    # the count: attributes only, never through a link
    assert "0x00200000 | 0x02000000" in s and "CreateFileW(path, 0x80, 7" in s
    walk = s[s.index("function Assert-NoLinks"):s.index("# what this reset disabled")]
    assert "Test-OneName $c.FullName" in walk


@pytest.mark.parametrize("ps", [p for p in (shutil.which("pwsh"), PS51 if Path(PS51).exists()
                                            else None) if p])
def test_the_reset_script_parses_in_both_powershells(ps, tmp_path):
    script = tmp_path / "parse.ps1"
    script.write_text(
        "param([string]$Path)\n$t = $null; $e = $null\n"
        "[void][System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$t, [ref]$e)\n"
        "if ($e.Count) { $e | ForEach-Object { $_.Message }; exit 1 }\n", encoding="utf-8")
    p = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                        str(script), "-Path", str(WIN_DIR / "studio-reset.ps1")],
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr


def test_the_scripts_are_lf_and_ascii_where_they_changed():
    for name in ("foundry-slot", "robloxstudio-mcp", "studio-mcp-official", "studio-reset.ps1"):
        b = (WIN_DIR / name).read_bytes()
        assert b"\r" not in b and all(c < 128 for c in b), name
    assert b"\r" not in (WIN_DIR / "slot-secrets").read_bytes()
