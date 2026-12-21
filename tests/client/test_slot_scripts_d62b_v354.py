"""v0.181.354 (D62 part 2): a Windows slot's scripts for a change of user, slot side.

- Contract 1: `foundry-slot reseed --signout` reads three lines of standard input (the password,
  the coordinator's attempt id, the slot's new key or "-"); a new key is written by
  account-setup.ps1 -WriteSlotKey (on its standard input, never printed) after the reset and
  before the settings pull ("reseed: slot key written"); account-setup.ps1's setup makes the lanes
  key again with the helper foundry_client.slot_lanes_key (its own tests:
  tests/test_slot_lanes_key_d62b_v354.py) and moves it to lanes-key.txt with the lanes account
  on read.
- Contract 2: studio-reset.ps1 reads the attempt and prints "studio password: set for <account>
  (attempt <attempt>)"; foundry-slot passes on only that line with its own attempt.
- Contract 4: `foundry-slot lane-keys` (the admin's pull, then account-setup.ps1 -KeysOnly).
- B-07a: the busy check of a full reset (--signout), idle and lane-keys counts only the admin's
  own processes (slot-proc SLOT_PROC_MINE=1); every other busy check counts all (fix A354-2).
- A-M1/B-10: a game mirror the reseed makes is closed to other accounts (account-setup.ps1
  -Mirror) right after it is made; a failure removes it and fails the reseed.
- B-18: the reset lock's folder and file get their owner and ACL back before use.
- On every reseed of a slot with a Studio account, account-setup.ps1 -PlaceOnly writes that
  account's place, universe and never-sync places again from the pull (the relay's reopen takes
  the place only from its client.toml).
- The Store app registrations of both SIDs go on a full reset (a failure is a warning).

foundry-slot runs under Git bash with stand-ins (tests/client/test_windows_foundry_slot_w3a_v346.py's
fixture). PowerShell is never run against this PC's accounts, ACLs, processes or registry: the
scripts' own functions and blocks are cut from their text and run with -File under pwsh and
Windows PowerShell 5.1, with every system call (icacls, the CIM process list and owners, the
Appx cmdlets, the record's owner and ACL reads, tasks) replaced by recording stand-ins."""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.client.test_account_setup_d62_v353 import (
    LANES_SID, STUDIO_SID, STUBS, KILO_KEY, OC_KEY, _layout, _parts, _ps_map, _q, _junction)
from tests.client.test_windows_foundry_slot_w3a_v346 import (  # noqa: F401
    WIN_DIR, _as_lanes, _me, _posix, _write, needs_bash, relay, slot)

PS51 = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SHELLS = [x for x in (shutil.which("pwsh"), PS51 if Path(PS51).exists() else None) if x]
needs_ps = pytest.mark.skipif(not SHELLS, reason="no PowerShell")

PW = "Abcd-Efgh-2345-Jkmn-Pqrs"
ATT = "0123456789abcdef"
# test values only (never a real key): they must never be printed
NEW_KEY = "fnd_testslot354_newkey_0000000000000001"
LANES_KEY = "fnd_testlanes354_value_0000001"
SET = f"studio password: set for slotstudio (attempt {ATT})"


def _read(p: Path):
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


# ------------------------------------------------------------------ foundry-slot (Git bash)

def _signout_env(slot, tmp_path):
    """A Studio account in slot.env and a stand-in PowerShell: the reset (it records its
    standard input's two lines and prints its own lines, a password line for another attempt
    and the old form too), the slot key's write (to the fixture's stand-in, after an "order"
    line in secrets.log, where the pull's stand-in writes too) and account-setup -IfDue."""
    root = slot["root"]
    _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8") + "STUDIO_USER=slotstudio\n")
    lg = _posix(tmp_path / "logs")
    ps = _write(tmp_path / "fakeps-354", f'''#!/usr/bin/env bash
case "$*" in
    *" -WriteSlotKey"*) echo key >> "{lg}/secrets.log"; exec bash "$FAKE_PS_BASE" "$@" ;;
    *" -Mirror "*|*" -PlaceOnly"*) exec bash "$FAKE_PS_BASE" "$@" ;;
    *" -IfDue"*) echo "account-setup: nothing due"; exit 0 ;;
esac
printf '%s\\n' "$*" >> "{lg}/ps_args.log"
IFS= read -r a; IFS= read -r b; IFS= read -r c
printf '%s\\n%s\\n%s\\n' "$a" "$b" "${{c:-<none>}}" > "{lg}/ps_stdin.txt"
echo "studio-reset: disabled slotstudio (it stays so if anything below fails)"
echo "studio password: set for slotstudio (attempt ffffffffffffffff)"
echo "studio password: set for slotstudio"
echo "studio password: set for slotstudio (attempt $b)"
echo "studio-reset: signed out"
''')
    return {"FOUNDRY_POWERSHELL": _posix(ps), "FOUNDRY_STUDIO_RESET": _posix(WIN_DIR / "studio-reset.ps1")}


@needs_bash
def test_signout_reads_three_lines_and_writes_the_new_slot_key_before_the_pull(slot, tmp_path):
    env = _signout_env(slot, tmp_path)
    root, log = slot["root"], slot["log"]
    r = slot["run"]("reseed", "--project", "other", "--signout",
                    _input=f"{PW}\n{ATT}\n{NEW_KEY}\n", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout.splitlines()
    # the reset got the password and the attempt, one line each, and nothing more
    assert _read(tmp_path / "logs" / "ps_stdin.txt") == [PW, ATT, "<none>"]
    # only this attempt's password line is passed on (C-5)
    assert [x for x in out if x.startswith("studio password")] == [SET]
    i = out.index("reseed: slotstudio signed out (its password reset, its Roblox sign-in removed)")
    assert out[i + 1] == "reseed: slot key written"
    # the key went to account-setup -WriteSlotKey on its standard input only, before the pull
    assert (tmp_path / "logs" / "slotkey.txt").read_text(encoding="utf-8") == NEW_KEY
    calls = log("slotkey.log")
    assert calls == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                     f"{slot['env']['FOUNDRY_ACCOUNT_SETUP']} -Root {_posix(root)} -WriteSlotKey"
                     f"|{len(NEW_KEY)}"]
    assert log("secrets.log") == ["key", "secrets other"]
    # never printed, never on a command line
    for x in (NEW_KEY, PW):
        assert x not in r.stdout + r.stderr
    assert NEW_KEY not in "".join(_read(tmp_path / "logs" / "ps_args.log"))
    # "-": no key written, no line
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=f"{PW}\n{ATT}\n-\n", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "reseed: slot key written" not in r.stdout and not log("slotkey.log")
    assert log("secrets.log") == ["secrets other"]


@needs_bash
def test_signout_refuses_standard_input_that_is_not_the_three_lines(slot, tmp_path):
    env = _signout_env(slot, tmp_path)
    root, log = slot["root"], slot["log"]
    before = (root / "slot.env").read_text(encoding="utf-8")
    cases = [
        (f"{PW}\n", "needs the attempt id on standard input's second line"),
        (f"{PW}\n0123456789ABCDEF\n-\n", "needs the attempt id on standard input's second line"),
        (f"{PW}\n0123456789abcde\n-\n", "needs the attempt id on standard input's second line"),
        (f"{PW}\n{ATT}\n", "needs the slot's new key or - on standard input's third line"),
        (f"{PW}\n{ATT}\nshort\n", "needs the slot's new key or - on standard input's third line"),
        (f"{PW}\n{ATT}\nhas a space in it 0123456789\n", "needs the slot's new key or -"),
    ]
    for given, why in cases:
        r = slot["run"]("reseed", "--project", "other", "--signout", _input=given, **env)
        assert r.returncode == 2 and why in r.stderr, (given, r.stderr)
        assert PW not in r.stdout + r.stderr
    # --studio-only never takes a key (the same owner: the slot key stays)
    r = slot["run"]("reseed", "--project", "other", "--signout", "--studio-only",
                    _input=f"{PW}\n{ATT}\n{NEW_KEY}\n", **env)
    assert r.returncode == 2 and "--studio-only takes no new slot key" in r.stderr
    assert NEW_KEY not in r.stdout + r.stderr
    # nothing ran, nothing changed
    assert not (tmp_path / "logs" / "ps_args.log").exists() and not log("slotkey.log")
    assert (root / "slot.env").read_text(encoding="utf-8") == before
    assert not (root / ".slot.lock.d").exists()
    # a CR inside a line is refused like any other character (the coordinator sends LF lines;
    # one CR at a line's end is dropped. Before v0.181.364 this case sent CRLF lines, which only
    # Windows' text mode made into a CR the script keeps). A CR at a line's end being dropped is
    # in every good case above on Windows, where text mode sends each line with CRLF
    r = slot["run"]("reseed", "--project", "other", "--signout",
                    _input=f"{PW[:8]}\r{PW[8:]}\n{ATT}\n{NEW_KEY}\n", **env)
    assert r.returncode == 2 and not log("slotkey.log")
    assert "--signout needs the new password on standard input" in r.stderr, r.stderr


@needs_bash
def test_a_slot_key_that_was_not_written_fails_the_reseed_before_the_pull(slot, tmp_path):
    env = _signout_env(slot, tmp_path)
    log = slot["log"]
    r = slot["run"]("reseed", "--project", "other", "--signout",
                    _input=f"{PW}\n{ATT}\n{NEW_KEY}\n", FAKE_SLOTKEY="fail", **env)
    assert r.returncode == 1, r.stdout + r.stderr
    assert r.stderr.strip() == ("foundry-slot: the slot's new key was not written (account-setup rc 1: "
                                "account-setup: FAIL slot-key.txt could not be put in place); the "
                                "next reseed tries again"), r.stderr
    assert "reseed: slot key written" not in r.stdout
    assert log("secrets.log") == ["key"]                     # never pulled with the old key
    assert NEW_KEY not in r.stdout + r.stderr
    # the reset's password line was passed on (the coordinator confirms it)
    assert SET in r.stdout.splitlines()


@needs_bash
def test_a_new_game_mirror_is_closed_right_after_it_is_made(slot, tmp_path):
    root, log = slot["root"], slot["log"]
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (root / "Other.git" / "HEAD").exists()
    assert log("mirror.log") == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                                 f"{slot['env']['FOUNDRY_ACCOUNT_SETUP']} -Root {_posix(root)} "
                                 f"-Mirror {_posix(root)}/Other.git"]
    assert (f"made the game mirror {_posix(root)}/Other.git (closed to other accounts: administrators, "
            "SYSTEM; slotlanes reads)") in r.stdout
    # a mirror that is there: not made, not touched
    r = slot["run"]("reseed", "--project", "other", "--game", "Other")
    assert r.returncode == 0 and not log("mirror.log")
    # its permissions fail: the mirror goes again (the next reseed makes and closes it), and
    # nothing else changed (no mark, slot.env as it was, no pull)
    (root / "state" / ".reseeded").unlink()
    before = (root / "slot.env").read_text(encoding="utf-8")
    log("secrets.log")
    r = slot["run"]("reseed", "--project", "third", "--game", "Third", FAKE_MIRROR="fail")
    assert r.returncode == 1, r.stdout + r.stderr
    assert r.stderr.strip() == (f"foundry-slot: the new game mirror {_posix(root)}/Third.git could not "
                                "be closed to other accounts (account-setup rc 1: account-setup: FAIL "
                                "icacls exited 5); it was removed, the next reseed makes it again")
    assert not (root / "Third.git").exists() and not (root / "state" / ".reseeded").exists()
    assert (root / "slot.env").read_text(encoding="utf-8") == before and not log("secrets.log")
    assert not (root / ".slot.lock.d").exists() and len(log("mirror.log")) == 1
    # no account-setup.ps1 (older scripts): refused before anything changes
    r = slot["run"]("reseed", "--project", "third", "--game", "Third",
                    FOUNDRY_ACCOUNT_SETUP=_posix(tmp_path / "none.ps1"))
    assert r.returncode == 1 and "to close the new game mirror" in r.stderr
    assert "(v0.181.354 or newer)" in r.stderr and not (root / "Third.git").exists()
    assert not log("mirror.log") and not (root / ".slot.lock.d").exists()


@needs_bash
def test_lane_keys_pulls_then_writes_the_keys_again(slot, tmp_path):
    root, log = slot["root"], slot["log"]
    lg = _posix(tmp_path / "logs")
    ps = _write(tmp_path / "fakeps-keys", f'''#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{lg}/keys_args.log"
echo setup >> "{lg}/secrets.log"
case "${{FAKE_KEYS:-done}}" in
    done) printf 'account-setup: the record read\\r\\n'; echo "noise"
          echo "account-setup: warning: no foundry_key_opencode.txt in C:\\Foundry\\studio-slot\\admin-secrets yet"
          echo "account-setup: keys done" ;;
    fail) echo "account-setup: FAIL the accounts' setup is due"; exit 1 ;;
    odd) echo "account-setup: keys done"; echo "account-setup: more" ;;
esac
''')
    env = {"FOUNDRY_POWERSHELL": _posix(ps)}
    r = slot["run"]("lane-keys", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines() == [
        "account-setup: the record read",
        "account-setup: warning: no foundry_key_opencode.txt in C:\\Foundry\\studio-slot\\admin-secrets yet",
        "account-setup: keys done", "lane-keys: done"]
    assert log("keys_args.log") == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                                    f"{slot['env']['FOUNDRY_ACCOUNT_SETUP']} -Root {_posix(root)} -KeysOnly"]
    # the admin's pull first (the slot's project and slot.env unchanged)
    assert log("secrets.log") == ["secrets crash", "setup"]
    assert not (root / ".slot.lock.d").exists()
    for mode, why in (("fail", "account-setup rc 1: account-setup: FAIL the accounts' setup is due"),
                      ("odd", "account-setup rc 0: account-setup: more")):
        r = slot["run"]("lane-keys", FAKE_KEYS=mode, **env)
        assert r.returncode == 1 and r.stderr.strip() == (
            f"foundry-slot: the lanes account's keys were not written again ({why})"), r.stderr
        assert "lane-keys: done" not in r.stdout
    log("keys_args.log"); log("secrets.log")
    # a pull that fails: the keys are not touched
    r = slot["run"]("lane-keys", FAKE_SECRETS_RC="3", **env)
    assert r.returncode == 1 and "were not pulled from the router (slot-secrets rc 3" in r.stderr
    assert not log("keys_args.log") and log("secrets.log") == ["secrets crash"]
    # busy (a gate of the admin's): nothing done, exit 3, the lock given back
    r = slot["run"]("lane-keys", FAKE_BUSY="0", **env)
    assert r.returncode == 3 and r.stdout.startswith("busy: running on the slot: ")
    assert not log("secrets.log") and not log("keys_args.log") and not (root / ".slot.lock.d").exists()
    # never as the lanes account; no script: older scripts
    _as_lanes(root, _me())
    r = slot["run"]("lane-keys", **env)
    assert r.returncode == 1 and "lane-keys runs as the admin account" in r.stderr
    _as_lanes(root, "slotlanes")
    r = slot["run"]("lane-keys", FOUNDRY_ACCOUNT_SETUP=_posix(tmp_path / "none.ps1"), **env)
    assert r.returncode == 1 and "(v0.181.354 or newer)" in r.stderr
    assert not log("keys_args.log") and not log("secrets.log")
    # the usage names it
    r = slot["run"]("--help")
    assert "foundry-slot lane-keys" in r.stdout


def _mine_proc(tmp_path, slot):
    """A stand-in slot-proc for the busy check: it records SLOT_PROC_MINE for each busy call and
    answers as the real one would with a lanes-account lane session running and nothing of the
    admin's (FAKE_LANE=1): busy with every account's processes, idle with only the admin's."""
    lg = _posix(tmp_path / "logs")
    return _write(tmp_path / "slot-proc-mine", f"""#!/usr/bin/env bash
if [ "$1" = busy ]; then
    case "$2" in *foundry_coordinator*)
        echo "busy|${{SLOT_PROC_MINE:-}}" >> "{lg}/mine.log"
        if [ "${{FAKE_LANE:-0}}" = 1 ] && [ "${{SLOT_PROC_MINE:-}}" != 1 ]; then
            echo "5151 python -m foundry_coordinator.lanes.worker"; exit 0
        fi
        exit 10 ;;
    esac
    echo "other|${{SLOT_PROC_MINE:-}}" >> "{lg}/mine.log"
fi
exec bash "{slot['env']['FOUNDRY_SLOT_PROC']}" "$@"
""")


@needs_bash
def test_fix354_only_a_full_reset_idle_and_lane_keys_count_only_the_admins_processes(slot, tmp_path):
    """A354-2: the admin-only busy filter (SLOT_PROC_MINE=1) is for `reseed --signout` without
    --studio-only (its reset ends both accounts' processes), `idle` (the installer's check before
    its release move) and `lane-keys` only. A plain reseed, --studio-only and status count every
    account's processes again (a running lane session keeps a same-owner reseed off), and the
    doctor's Studio and Rojo checks never narrow. A SLOT_PROC_MINE=1 in the caller's environment
    narrows nothing."""
    root, log = slot["root"], slot["log"]
    proc = _posix(_mine_proc(tmp_path, slot))
    sig = _signout_env(slot, tmp_path)
    # (the signout's stand-in PowerShell answers -IfDue and -PlaceOnly for every reseed: slot.env
    # names a Studio account now)
    keys = {**sig, "FOUNDRY_POWERSHELL": _posix(_keys_ps(tmp_path))}
    cases = [
        (("idle",), {}, "", "1"),
        (("status",), {}, "", ""),
        (("status",), {"SLOT_PROC_MINE": "1"}, "", ""),
        (("reseed", "--project", "crash", "--game", "Crash"), {}, "", ""),
        (("reseed", "--project", "crash", "--game", "Crash"), {"SLOT_PROC_MINE": "1"}, "", ""),
        (("reseed", "--project", "other", "--signout"), sig, f"{PW}\n{ATT}\n-\n", "1"),
        (("reseed", "--project", "other", "--signout", "--studio-only"), sig, f"{PW}\n{ATT}\n-\n", ""),
        (("lane-keys",), keys, "", "1"),
    ]
    # nothing running: each verb does its work, and its one busy call says which processes count
    for verb, env, inp, mine in cases:
        r = slot["run"](*verb, _input=inp, **{**sig, "FOUNDRY_SLOT_PROC": proc, **env})
        assert r.returncode == 0, (verb, r.stdout + r.stderr)
        got = [x for x in log("mine.log") if x.startswith("busy|")]
        assert got == [f"busy|{mine}"], (verb, got)
        for f in ("ps_args.log", "ps_stdin.txt", "secrets.log", "keys_args.log", "place.log", "slotkey.log"):
            log(f)
        (tmp_path / "logs" / "ps_stdin.txt").unlink(missing_ok=True)
    # a lanes-account lane session running (no gate marker): the plain reseed, --studio-only and
    # status see it; idle, lane-keys and the full reset do not
    lane = {**sig, "FAKE_LANE": "1", "FOUNDRY_SLOT_PROC": proc}
    r = slot["run"]("reseed", "--project", "other", "--game", "Crash", **lane)
    assert r.returncode == 3, r.stdout + r.stderr
    assert r.stdout.splitlines()[-1] == ("busy: running on the slot: 5151 python -m "
                                         "foundry_coordinator.lanes.worker"), r.stdout
    assert not log("secrets.log") and not (root / ".slot.lock.d").exists()
    r = slot["run"]("reseed", "--project", "other", "--signout", "--studio-only",
                    _input=f"{PW}\n{ATT}\n-\n", **lane)
    assert r.returncode == 3 and r.stdout.startswith("busy: running on the slot: 5151 "), r.stdout + r.stderr
    assert not log("ps_args.log") and not log("secrets.log")
    r = slot["run"]("status", **lane)
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == (
        "busy: running on the slot: 5151 python -m foundry_coordinator.lanes.worker"), r.stdout
    r = slot["run"]("idle", **lane)
    assert r.returncode == 0 and r.stdout.strip() == "idle", r.stdout + r.stderr
    r = slot["run"]("lane-keys", **{**lane, **keys})
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "lane-keys: done", r.stdout + r.stderr
    log("secrets.log"); log("keys_args.log")
    r = slot["run"]("reseed", "--project", "other", "--signout",
                    _input=f"{PW}\n{ATT}\n-\n", **lane)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(log("ps_args.log")) == 1                     # the reset ran
    log("mine.log")
    # the doctor's own Studio and Rojo checks never ask for the admin's processes only
    r = slot["run"]("doctor", "--project", "crash", "--place-id", "333", FOUNDRY_SLOT_PROC=proc)
    got = log("mine.log")
    assert got and all(x == "other|" for x in got), got
    # the text: one busy call, the filter only from its argument
    fs = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    assert "SLOT_PROC_MINE=1" not in fs
    br = fs[fs.index("busy_reason() {"):fs.index("LOCK_DIR=")]
    assert 'out=$(SLOT_PROC_MINE="$mine" "$PROC" busy "$BUSY_PATTERN" 2>&1)' in br
    # (v0.181.355, slot upgrade: `upgrade` counts only the admin's processes too, as idle does;
    # tests/client/test_slot_upgrade_v355.py checks it)
    assert sorted(re.findall(r"busy_reason(?: \S+)?\)", fs)) == sorted(
        ["busy_reason $bmode)", "busy_reason mine)", "busy_reason mine)", "busy_reason mine)", "busy_reason)"])
    rs = fs[fs.index("\nreseed() {"):fs.index("\nlane_keys() {")]
    assert '[ "$SIGNOUT" = 1 ] && [ "$STUDIO_ONLY" = 0 ] && bmode=mine' in rs


# ------------------------------------------------------------------ slot-proc (PowerShell)

def _slot_proc_body():
    s = (WIN_DIR / "slot-proc").read_text(encoding="utf-8")
    i = s.index("-NonInteractive -Command '") + len("-NonInteractive -Command '")
    return s[i:s.rindex("'")]


PROC_STUBS = r'''
$global:procs = @()
function Get-CimInstance { $global:procs }
function Invoke-CimMethod($InputObject, $MethodName) {
    if ($MethodName -ne "GetOwnerSid") { throw "not expected: $MethodName" }
    $o = [string]$InputObject.FakeOwner
    if ($o -eq "throw") { throw "access denied" }
    if ($o -eq "fail") { return [pscustomobject]@{ ReturnValue = 2; Sid = $null } }
    if ($o -eq "me") { $o = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
    return [pscustomobject]@{ ReturnValue = 0; Sid = $o }
}
function P([int]$Id, [string]$Cmd, [string]$Owner) {
    [pscustomobject]@{ ProcessId = $Id; ParentProcessId = 1; CommandLine = $Cmd; Name = "python.exe";
                       CreationDate = (Get-Date).AddMinutes(-5); FakeOwner = $Owner }
}
$global:procs = @(
    (P 101 "python -m foundry_coordinator.studio_calls lanes" "S-1-5-21-1-2-3-1002"),
    (P 102 "bash slot-checkout slot/T1" "throw"),
    (P 103 "python -m foundry_client.mcp_relay connect official" "fail")
)
if ($env:TEST_MINE_TOO -eq "1") { $global:procs += (P 104 "python -m foundry_coordinator.slots run" "me") }
'''


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_slot_proc_counts_only_its_own_accounts_processes_when_asked(tmp_path, shell):
    body = _slot_proc_body()
    script = tmp_path / "proc.ps1"
    pat = "foundry_coordinator[.]|slot-checkout|foundry_client[.]mcp_relay +connect"

    def run(mine, too):
        script.write_text(PROC_STUBS + body, encoding="utf-8")
        env = {**os.environ, "SLOT_PROC_PATTERN": pat, "SLOT_PROC_VERB": "busy",
               "SLOT_PROC_MINE": mine, "TEST_MINE_TOO": too}
        return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-File", str(script)], capture_output=True, text=True, timeout=120, env=env)
    # without SLOT_PROC_MINE: every account's matching process (the coordinator's own guard)
    r = run("", "0")
    assert r.returncode == 0 and [x.split()[0] for x in r.stdout.splitlines()] == ["101", "102", "103"], r.stdout + r.stderr
    # with it: another account's process, one whose owner cannot be read, one whose owner call
    # failed: none counts
    r = run("1", "0")
    assert r.returncode == 10 and r.stdout.strip() == "", r.stdout + r.stderr
    # this account's own process counts
    r = run("1", "1")
    assert r.returncode == 0 and r.stdout.splitlines() == ["104 python -m foundry_coordinator.slots run"], r.stdout + r.stderr


# ------------------------------------------------------------------ account-setup.ps1 (PowerShell)

MORE_STUBS = r'''
function Read-InputLine { return $InputLine }
'''


def _setup(shell, tmp_path, lay, mark=False, keys_only=False, write_key=False, mirror="",
           input_line=None, lk_rc=0, lk_value=LANES_KEY, disabled=(), sids=None, if_due=False,
           place_only=False, studio_rc=0):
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
    sids = sids or {"slotlanes": LANES_SID, "slotstudio": STUDIO_SID}
    _s, head, main = _parts()
    il = "$null" if input_line is None else _q(input_line)
    pre = (f"$Root = {_q(lay['root'])}\n$IfDue = ${str(bool(if_due)).lower()}\n"
           f"$SlotEnv = {_q(lay['slot_env'])}\n$Log = {_q(log)}\n$Got = {_q(got)}\n"
           f"$Mark = {_q(m)}\n$BadOwner = ''\n$BadWriter = ''\n"
           f"$AsRc = @{{ slotlanes = 0; slotstudio = {int(studio_rc)}; rokit = 0; git = 0 }}\n"
           "$Sids = @{ " + "; ".join(f"{k} = {_q(v)}" for k, v in sids.items()) + " }\n"
           "$Disabled = @(" + ", ".join(_q(x) for x in disabled) + ")\n"
           "$GitExe = 'C:\\Program Files\\Git\\cmd\\git.exe'\n$NoTask = ''\n"
           f"$TaskUser = {_ps_map({})}\n$TaskExe = {_ps_map({})}\n$TaskLogon = {_ps_map({})}\n"
           f"$TaskArgs = {_ps_map({})}\n$TaskDir = {_ps_map({})}\n"
           f"$KeysOnly = ${str(bool(keys_only)).lower()}\n$WriteSlotKey = ${str(bool(write_key)).lower()}\n"
           f"$Mirror = {_q(mirror)}\n$InputLine = {il}\n$LkRc = {int(lk_rc)}\n$LkValue = {_q(lk_value)}\n"
           f"$PlaceOnly = ${str(bool(place_only)).lower()}\n")
    script = tmp_path / "t.ps1"
    script.write_text(pre + head + STUBS + MORE_STUBS + main, encoding="utf-8")
    r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(script)], capture_output=True, text=True, timeout=180)
    return r, log.read_text(encoding="utf-8").splitlines()


def _got(tmp_path, name):
    f = tmp_path / "rec" / "got" / (name + ".json")
    return json.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else None


def _stage_rx(root):
    return re.escape(str(root)) + r"\\\.new-[0-9a-f]{32}"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_setup_makes_the_lanes_key_again(tmp_path, shell):
    lay = _layout(tmp_path)
    root = lay["root"]
    r, log = _setup(shell, tmp_path, lay, mark=True, if_due=True)
    out = r.stdout.splitlines()
    assert r.returncode == 0 and out[-1] == "account-setup: done", r.stdout + r.stderr
    # right after the client secrets, before the accounts' own steps
    i = out.index("account-setup: lanes key made again")
    assert out[i - 1].startswith("account-setup: wrote ") and "client-secrets.json" in out[i - 1]
    lk = root / "studio-slot" / "lanes-key.txt"
    assert lk.read_text(encoding="utf-8") == LANES_KEY
    assert LANES_KEY not in r.stdout + r.stderr
    # the helper wrote into an admin-only folder of the root; the key moved with the lanes
    # account on read (Write-Private: staged, its own permissions, then moved)
    ic = [x for x in log if x.startswith("icacls ")]
    kx = [x for x in log if x.startswith("lanes-key ")]
    assert len(kx) == 1
    stage = kx[0].split(" ", 1)[1].rsplit("\\", 1)[0]
    assert re.fullmatch(_stage_rx(root), stage), kx
    assert kx[0] == f"lanes-key {stage}\\lanes-key.txt"
    closed = (f"icacls {stage} /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F "
              "/L | exists=True")
    assert closed in ic and log.index(closed) < log.index(kx[0])
    w = [x for x in ic if "\\lanes-key.txt " in x]
    assert len(w) == 2 and w[1].endswith(f"/inheritance:r /grant:r *S-1-5-32-544:(F) *S-1-5-18:(F) "
                                         f"*{LANES_SID}:(R) /L | exists=True"), w
    assert not [p for p in root.iterdir() if p.name.startswith(".new-")]
    # the mark goes only after it all
    assert log[-1] == "clear"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_lanes_key_that_is_not_made_fails_the_setup(tmp_path, shell):
    lay = _layout(tmp_path)
    root = lay["root"]
    r, log = _setup(shell, tmp_path, lay, mark=True, if_due=True, lk_rc=1)
    assert r.returncode == 1, r.stdout + r.stderr
    assert r.stdout.splitlines()[-1] == (
        "account-setup: FAIL the lanes key was not made again (slot_lanes_key exit 1: slot_lanes_key: "
        "the router gave no lanes key: a test): slotlanes cannot pull the slot's secrets; the next "
        "reseed tries again")
    assert (tmp_path / "mark").exists() and "clear" not in log and "start" not in log
    assert not (root / "studio-slot" / "lanes-key.txt").exists()
    assert not [p for p in root.iterdir() if p.name.startswith(".new-")]
    # an answer that is not a client key: nothing written
    r, log = _setup(shell, tmp_path, lay, mark=True, if_due=True, lk_value="not a key!")
    assert r.returncode == 1 and r.stdout.splitlines()[-1] == (
        "account-setup: FAIL the router's lanes key is not a client key: nothing written")
    assert not (root / "studio-slot" / "lanes-key.txt").exists() and "not a key!" not in r.stdout


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_write_slot_key_writes_standard_inputs_key_admin_only(tmp_path, shell):
    lay = _layout(tmp_path)
    root = lay["root"]
    # no mark needed, no record read: only the key
    r, log = _setup(shell, tmp_path, lay, write_key=True, input_line=NEW_KEY + "\r")
    assert r.returncode == 0 and r.stdout.splitlines() == ["account-setup: slot key written"], r.stdout + r.stderr
    f = root / "studio-slot" / "slot-key.txt"
    assert f.read_text(encoding="utf-8") == NEW_KEY and NEW_KEY not in r.stdout + r.stderr
    ic = [x for x in log if x.startswith("icacls ")]
    assert len(ic) == 3 and log == ic, log
    assert re.fullmatch(r"icacls " + _stage_rx(root) + r" /inheritance:r /grant:r \*S-1-5-32-544:\(OI\)\(CI\)F "
                        r"\*S-1-5-18:\(OI\)\(CI\)F /L \| exists=True", ic[0]), ic
    assert ic[1].endswith("\\slot-key.txt /setowner *S-1-5-32-544 /L | exists=True")
    # administrators and SYSTEM only: no other account reads it
    assert ic[2].endswith("\\slot-key.txt /inheritance:r /grant:r *S-1-5-32-544:(F) *S-1-5-18:(F) /L | exists=True")
    # an old key there is replaced
    r, log = _setup(shell, tmp_path, lay, write_key=True, input_line="fnd_testslot354_second_0000000000000002")
    assert r.returncode == 0 and f.read_text(encoding="utf-8") == "fnd_testslot354_second_0000000000000002"
    # no key, or not a key: refused, the file as it was
    for bad in (None, "", "has a space 0123456789abcdef", "x" * 201, "fnd_short"):
        r, log = _setup(shell, tmp_path, lay, write_key=True, input_line=bad)
        assert r.returncode == 1 and r.stdout.splitlines()[-1] == (
            "account-setup: FAIL no slot key on standard input (20 to 200 letters, digits, _ and -)"), (bad, r.stdout)
        assert log == [] and f.read_text(encoding="utf-8") == "fnd_testslot354_second_0000000000000002"
    # one mode at a time
    r, log = _setup(shell, tmp_path, lay, write_key=True, if_due=True, mark=True, input_line=NEW_KEY)
    assert r.returncode == 1 and "each go alone" in r.stdout and log == []


def _mirror(lay, name="Crash.git"):
    m = lay["root"] / "studio-slot" / name
    (m / "refs" / "heads").mkdir(parents=True)
    (m / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (m / "config").write_text("[core]\n\tbare = true\n", encoding="utf-8")
    return m


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_mirror_closes_a_new_game_mirror_to_other_accounts(tmp_path, shell):
    lay = _layout(tmp_path)
    m = _mirror(lay)
    # as foundry-slot passes it (forward slashes)
    r, log = _setup(shell, tmp_path, lay, mirror=str(m).replace("\\", "/"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines() == [f"account-setup: mirror closed {m} (administrators and SYSTEM; "
                                     "slotlanes reads)"]
    assert log == [
        f"icacls {m} /setowner *S-1-5-32-544 /T /L /Q | exists=True",
        f"icacls {m} /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F "
        f"*{LANES_SID}:(OI)(CI)RX /L /Q | exists=True",
        f"icacls {m}\\* /reset /T /L /Q | exists=False"]
    # not a game mirror of this slot: refused, nothing changed
    other = tmp_path / "Elsewhere.git"
    other.mkdir()
    fgit = _mirror(lay, "foundry.git")
    for bad in (str(other), str(fgit), str(lay["root"] / "studio-slot" / "Missing.git"),
                str(lay["root"] / "studio-slot" / "lanes"), str(lay["root"] / "studio-slot" / ".x.git")):
        r, log = _setup(shell, tmp_path, lay, mirror=bad)
        assert r.returncode == 1 and log == [], (bad, r.stdout)
        assert ("-Mirror takes a game mirror" in r.stdout or "there is no game mirror" in r.stdout), r.stdout
    # a link in it: refused before any permission changes
    target = tmp_path / "target"
    target.mkdir()
    _junction(m / "refs" / "linked", target)
    r, log = _setup(shell, tmp_path, lay, mirror=str(m))
    assert r.returncode == 1 and "linked is a link" in r.stdout and log == [], r.stdout
    (m / "refs" / "linked").rmdir()
    # the lanes account must still be the one the installer recorded
    r, log = _setup(shell, tmp_path, lay, mirror=str(m),
                    sids={"slotlanes": "S-1-5-21-1111-2222-3333-1999", "slotstudio": STUDIO_SID})
    assert r.returncode == 1 and "is not the lanes account the installer set up" in r.stdout and log == []


def _lane_secrets(lay, doc):
    d = lay["root"] / "secrets" / "lane"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "client-secrets.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    return f


def _sec(f):
    return json.loads(f.read_text(encoding="utf-8-sig"))["foundry-client"]


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_keys_only_writes_the_foundry_keys_again_and_keeps_the_passwords(tmp_path, shell):
    lay = _layout(tmp_path)
    kp, op = "K" * 32, "O" * 32
    f = _lane_secrets(lay, {"foundry-client": {"KILO_SERVER_PASSWORD": kp, "OPENCODE_SERVER_PASSWORD": op}})
    # the Studio account need not be enabled: lanes only
    r, log = _setup(shell, tmp_path, lay, keys_only=True, disabled=(STUDIO_SID,))
    out = r.stdout.splitlines()
    assert r.returncode == 0 and out[-1] == "account-setup: keys done", r.stdout + r.stderr
    assert _sec(f) == {"KILO_SERVER_PASSWORD": kp, "OPENCODE_SERVER_PASSWORD": op,
                       "FOUNDRY_KEY_KILO": KILO_KEY, "FOUNDRY_KEY_OPENCODE": OC_KEY}
    assert "account-setup: restarted the lanes account's client (task 'Foundry lanes client')" in out
    assert "start" in log and "clear" not in log and not [x for x in log if x.startswith(("as ", "run ", "lanes-key"))]
    ic = [x for x in log if x.startswith("icacls ")]
    assert len(ic) == 3 and ic[2].endswith(f"*{LANES_SID}:(M) /L | exists=True"), ic
    for v in (kp, op, KILO_KEY, OC_KEY):
        assert v not in r.stdout + r.stderr
    assert not [x for x in out if "warning" in x]
    # again: nothing changed, nothing written, the client keeps running
    r, log = _setup(shell, tmp_path, lay, keys_only=True)
    assert r.returncode == 0 and r.stdout.splitlines()[-2:] == [
        "account-setup: the lanes account's Foundry keys are unchanged (its client keeps running)",
        "account-setup: keys done"], r.stdout
    assert "start" not in log and not [x for x in log if x.startswith("icacls ")]
    # a key the admin's pull no longer has: a warning, it leaves the file, the client restarts
    (lay["root"] / "studio-slot" / "admin-secrets" / "foundry_key_opencode.txt").unlink()
    r, log = _setup(shell, tmp_path, lay, keys_only=True)
    out = r.stdout.splitlines()
    assert r.returncode == 0 and out[-1] == "account-setup: keys done"
    assert [x for x in out if x.startswith("account-setup: warning: ")] == [
        f"account-setup: warning: no foundry_key_opencode.txt in {lay['root']}\\studio-slot\\admin-secrets "
        "yet (press Lanes: on for the slot on Access -> Machines): the lanes account's client has no "
        "FOUNDRY_KEY_OPENCODE"]
    assert "FOUNDRY_KEY_OPENCODE" not in _sec(f) and _sec(f)["KILO_SERVER_PASSWORD"] == kp and "start" in log


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_keys_only_refusals(tmp_path, shell):
    lay = _layout(tmp_path)
    # the setup is due: the reseed's setup does it all
    _lane_secrets(lay, {"foundry-client": {"KILO_SERVER_PASSWORD": "K" * 32, "OPENCODE_SERVER_PASSWORD": "O" * 32}})
    r, log = _setup(shell, tmp_path, lay, keys_only=True, mark=True)
    assert r.returncode == 1 and "the accounts' setup is due" in r.stdout and log == []
    # a password that is not one (the lanes account may write the file): a new one, a warning
    f = _lane_secrets(lay, {"foundry-client": {"KILO_SERVER_PASSWORD": "short", "OPENCODE_SERVER_PASSWORD": "O" * 32,
                                               "EXTRA": "x", "bad key": "y", "NUM": 5}})
    r, log = _setup(shell, tmp_path, lay, keys_only=True)
    assert r.returncode == 0, r.stdout
    sec = _sec(f)
    assert re.fullmatch(r"[A-Za-z0-9_-]{32}", sec["KILO_SERVER_PASSWORD"]) and sec["OPENCODE_SERVER_PASSWORD"] == "O" * 32
    assert set(sec) == {"KILO_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD", "FOUNDRY_KEY_KILO", "FOUNDRY_KEY_OPENCODE"}
    assert any("KILO_SERVER_PASSWORD in" in x and "was missing or not a password" in x for x in r.stdout.splitlines())
    # no file, or not the client's secrets: the full setup has not run
    for text in (None, "{not json", json.dumps({"other": {}}), "x" * 70000):
        if text is None:
            f.unlink()
        else:
            f.write_text(text, encoding="utf-8")
        r, log = _setup(shell, tmp_path, lay, keys_only=True)
        assert r.returncode == 1 and "cannot be read (missing, too large or not the client's secrets)" in r.stdout, r.stdout
        assert "start" not in log and not [x for x in log if x.startswith("icacls ")]
    # the lane folder a link: never read or written through
    shutil.rmtree(lay["root"] / "secrets" / "lane")
    target = tmp_path / "t"
    target.mkdir()
    (target / "client-secrets.json").write_text(json.dumps({"foundry-client": {}}), encoding="utf-8")
    _junction(lay["root"] / "secrets" / "lane", target)
    r, log = _setup(shell, tmp_path, lay, keys_only=True)
    assert r.returncode == 1 and "lane is a link" in r.stdout and log == []
    # the lanes account disabled: named
    (lay["root"] / "secrets" / "lane").rmdir()
    r, log = _setup(shell, tmp_path, lay, keys_only=True, disabled=(LANES_SID,))
    assert r.returncode == 1 and "slotlanes is disabled" in r.stdout


def test_account_setup_text_for_the_new_modes():
    s = (WIN_DIR / "account-setup.ps1").read_text(encoding="utf-8")
    assert s.isascii()
    # the helper: the venv's python, -P, no PYTHONPATH, the app folder; never a key on a line
    h = s[s.index("function Invoke-LanesKeyHelper"):s.index("function Set-LanesKey")]
    assert "& $py -P -m foundry_client.slot_lanes_key --out $Out --slot-root $slotDir" in h
    assert '[Environment]::SetEnvironmentVariable("PYTHONPATH", $null, "Process")' in h
    assert "Push-Location -LiteralPath $app" in h
    # the key file: as the installer's (the lanes account reads it)
    k = s[s.index("function Set-LanesKey"):s.index("function Write-SlotKeyFromInput")]
    assert 'Write-Private (Join-Path $slotDir "lanes-key.txt") $k $Acct.Sid "R"' in k
    w = s[s.index("function Write-SlotKeyFromInput"):s.index("function Read-LanesRecord")]
    assert 'Write-Private (Join-Path $slotDir "slot-key.txt") $k }' in w
    assert not re.search(r"Say [^\n]*\$k\b", s)
    # Get-RokitEnvCommand is install\slot.ps1's copy, unchanged by this release
    main = s[s.index("# ------------------------------------------------------------------ the main flow"):]
    assert main.index("Set-LanesKey $lanesAcct") > main.index("Write-Private $storeFile")
    assert main.index("Set-LanesKey $lanesAcct") < main.index("Set-LanesRokitEnv $lanesAcct")
    assert main.index("if ($WriteSlotKey)") < main.index("# 1. the installer's record")
    assert main.index("if ($KeysOnly) { Update-LaneKeys") > main.index('Assert-KeptTask "Foundry lanes client"')


# ------------------------------------------------------------------ studio-reset.ps1 (PowerShell)

RESET_HEAD = ("$ErrorActionPreference = 'Stop'\n"
              "function Say([string]$t) { [Console]::Out.WriteLine(\"studio-reset: $t\") }\n"
              "function Fail([string]$t) { [Console]::Out.WriteLine(\"studio-reset: FAIL $t\"); exit 1 }\n")


def _reset_src():
    return (WIN_DIR / "studio-reset.ps1").read_text(encoding="utf-8")


APPX_STUBS = r'''
$global:removed = @()
function Get-UserAppx([string]$Sid) {
    if ($env:APPX_LIST_FAILS -eq "1") { throw "the AppX service is not running" }
    [Console]::Out.WriteLine("STUB list $Sid")
    @(
        [pscustomobject]@{ PackageFullName = "Microsoft.WindowsCalculator_1_x64__8wekyb3d8bbwe"; SignatureKind = "Store"; IsFramework = $false; NonRemovable = $false },
        [pscustomobject]@{ PackageFullName = "Microsoft.Windows.ShellExperienceHost_1_neutral"; SignatureKind = "System"; IsFramework = $false; NonRemovable = $false },
        [pscustomobject]@{ PackageFullName = "Microsoft.VCLibs.140.00_14_x64"; SignatureKind = "Store"; IsFramework = $true; NonRemovable = $false },
        [pscustomobject]@{ PackageFullName = "Microsoft.SecHealthUI_1_x64"; SignatureKind = "Store"; IsFramework = $false; NonRemovable = $true },
        [pscustomobject]@{ PackageFullName = "Roblox.Player_2_x64__abc"; SignatureKind = "Store"; IsFramework = $false; NonRemovable = $false },
        [pscustomobject]@{ PackageFullName = "Stuck.App_1_x64__zzz"; SignatureKind = "Developer"; IsFramework = $false; NonRemovable = $false }
    )
}
function Remove-UserAppx([string]$FullName, [string]$Sid) {
    if ($FullName -like "Stuck.*") { throw "0x80073CF1 package in use" }
    [Console]::Out.WriteLine("STUB remove $FullName $Sid")
}
'''


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_store_apps_of_an_account_go_on_a_full_reset(tmp_path, shell):
    s = _reset_src()
    fn = s[s.index("function Test-LocalSid"):s.index("\n", s.index("function Test-LocalSid"))] + "\n"
    appx = s[s.index("# v0.181.354 (D62): the account's per-user Store app"):s.index("# end of Remove-AccountAppx")]
    script = tmp_path / "appx.ps1"
    script.write_text(RESET_HEAD + fn + appx + APPX_STUBS +
                      "Remove-AccountAppx 'slotstudio' 'S-1-5-21-111-222-333-1001'\n", encoding="utf-8")

    def run(fails=""):
        env = {**os.environ, "APPX_LIST_FAILS": fails}
        return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-File", str(script)], capture_output=True, text=True, timeout=120, env=env)
    r = run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines() == [
        "STUB list S-1-5-21-111-222-333-1001",
        "STUB remove Microsoft.WindowsCalculator_1_x64__8wekyb3d8bbwe S-1-5-21-111-222-333-1001",
        "STUB remove Roblox.Player_2_x64__abc S-1-5-21-111-222-333-1001",
        "studio-reset: warning: could not remove the Store app Stuck.App_1_x64__zzz for slotstudio (0x80073CF1 package in use)",
        "studio-reset: removed 2 Store app registration(s) of slotstudio"]
    r = run("1")
    assert r.returncode == 0 and r.stdout.splitlines() == [
        "studio-reset: warning: could not list slotstudio's Store apps (the AppX service is not running): "
        "they stay registered for its SID"], r.stdout
    script.write_text(RESET_HEAD + fn + appx + APPX_STUBS + "Remove-AccountAppx 'x' 'S-1-5-32-544'\n",
                      encoding="utf-8")
    r = run()
    assert r.returncode == 1 and "FAIL 'S-1-5-32-544' is not a local account's SID" in r.stdout
    # both SIDs, on a full reset only, before the profiles go; a failure never stops the reset
    main = s[s.index("# 1. no sign-in, no ssh"):]
    full = main[main.index("$adminSid = $me.User.Value"):main.index("# 4. the old owner's")]
    assert full.index("Remove-AccountAppx $ax[0] $ax[1]") < full.index("Remove-Profile $Account $sid $adminSid")
    assert "@(@($Account, $sid), @($LanesUser, $lsid))" in full
    assert "catch { Say \"warning: could not remove $($ax[0])'s Store apps" in full
    # the real cmdlets, for that SID only
    assert "function Get-UserAppx([string]$Sid) { @(Get-AppxPackage -User $Sid -ErrorAction Stop) }" in s
    assert "Remove-AppxPackage -Package $FullName -User $Sid -ErrorAction Stop" in s


LOCK_STUBS = r'''
$global:ic = @()
function icacls.exe { $global:ic += ($args -join " "); [Console]::Out.WriteLine("STUB icacls " + ($args -join " ")); $n = $global:ic.Count; if ($env:ICACLS_FAIL_AT -eq "$n") { $global:LASTEXITCODE = 5 } else { $global:LASTEXITCODE = 0 } }
function Test-OneName([string]$p) { $true }
'''


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_reset_lock_gets_its_owner_and_acl_back_first(tmp_path, shell):
    """B-18: the lock folder (and the lock file when there) owned by administrators, its ACL
    reset, then nothing inherited and only administrators and SYSTEM, before the lock is taken."""
    s = _reset_src()
    block = s[s.index("$lockDir = Join-Path"):s.index("$lockFile = $null")]
    root = tmp_path / "Foundry"
    (root / ".studio-reset").mkdir(parents=True)
    script = tmp_path / "lock.ps1"
    script.write_text(RESET_HEAD + LOCK_STUBS + f"$Root = {_q(root)}\n" + block +
                      "[Console]::Out.WriteLine('lock ready')\n", encoding="utf-8")

    def run(fail_at=""):
        env = {**os.environ, "ICACLS_FAIL_AT": fail_at}
        return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-File", str(script)], capture_output=True, text=True, timeout=120, env=env)
    d = str(root / ".studio-reset")
    f = d + "\\reset.lock"
    r = run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines() == [
        f"STUB icacls {d} /setowner *S-1-5-32-544 /L /C /Q",
        f"STUB icacls {d} /reset /L /C /Q",
        f"STUB icacls {d} /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F /L /C /Q",
        "lock ready"]
    # the lock file left by an earlier reset: its owner and ACL too
    (root / ".studio-reset" / "reset.lock").write_text("", encoding="utf-8")
    r = run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines()[3:] == [f"STUB icacls {f} /setowner *S-1-5-32-544 /L /C /Q",
                                         f"STUB icacls {f} /reset /L /C /Q", "lock ready"]
    for at, why in (("1", f"could not give {d} back to administrators (icacls /setowner exited 5)"),
                    ("2", f"could not reset the permissions of {d} (icacls /reset exited 5)"),
                    ("3", f"could not close {d} to other accounts (icacls exited 5)"),
                    ("4", f"could not give {f} back to administrators (icacls exited 5)"),
                    ("5", f"could not give {f} back to administrators (icacls exited 5)")):
        r = run(at)
        assert r.returncode == 1 and r.stdout.splitlines()[-1] == f"studio-reset: FAIL {why}", (at, r.stdout)
    # every one with /L (never through a link), before the lock file is opened
    assert block.count("/L /C /Q") == 5
    assert block.index("/setowner") < block.index("/reset") < block.index("/inheritance:r")


def test_the_reset_binds_its_password_line_to_the_attempt():
    s = _reset_src()
    assert s.isascii()
    read = s[s.index("# the new password: one line"):s.index("$me = [Security.Principal.WindowsIdentity]")]
    assert read.index("$pw = [Console]::In.ReadLine()") < read.index("$attempt = [Console]::In.ReadLine()")
    assert "$attempt -cnotmatch '^[0-9a-f]{16}$'" in read
    assert s.count("studio password: set for") == 3      # the header's two and the line itself
    assert '[Console]::Out.WriteLine("studio password: set for $Account (attempt $attempt)")' in s
    # foundry-slot passes on only that form, with its own attempt
    fs = (WIN_DIR / "foundry-slot").read_text(encoding="utf-8")
    assert 'want="studio password: set for $STUDIO_USER (attempt $ATTEMPT)"' in fs
    assert "printf '%s\\n%s\\n' \"$NEWPW\" \"$ATTEMPT\" |" in fs


# ------------------------------------------------------------------ the Studio place (-PlaceOnly)

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_place_only_writes_the_studio_accounts_place_keys_as_that_account(tmp_path, shell):
    lay = _layout(tmp_path)
    # mark or not (a same-owner reseed has none); the lanes account need not be enabled
    for mark in (False, True):
        r, log = _setup(shell, tmp_path, lay, place_only=True, mark=mark, disabled=(LANES_SID,))
        out = r.stdout.splitlines()
        assert r.returncode == 0 and out[-1] == ("account-setup: studio place written for slotstudio "
                                                 "(place 4242)"), r.stdout + r.stderr
        # only those keys, as the Studio account, through workstation settings --force-all
        assert _got(tmp_path, "slotstudio") == {"studio": {"auto_reopen": True, "place_id": 4242,
                                                           "universe_id": 99, "never_place_ids": [11]}}
        assert _got(tmp_path, "slotlanes") is None
        assert [x.split(" :: ")[1].split(" | ")[0] for x in log if x.startswith("as ")] == [
            "-m foundry_client workstation settings --settings "
            f"{lay['root']}\\studio-slot\\setup\\slotstudio-client-settings.json --report-change --force-all"]
        assert log[0].startswith("as ") and STUDIO_SID in log[0] and len(log) == 1, log
        # nothing else: no secrets, no key, no client started, the mark as it was
        assert (tmp_path / "mark").exists() is mark
        assert not (lay["root"] / "secrets" / "lane").exists()
        assert list((lay["root"] / "studio-slot" / "setup").iterdir()) == []
    # two never-sync places, then none at all
    lay["slot_env"].write_text("STUDIO_OPEN='roblox-studio:1+placeId:5+universeId:6'\nROJO_NEVER_PLACE_IDS='11 12'\n",
                               encoding="utf-8")
    r, log = _setup(shell, tmp_path, lay, place_only=True)
    assert r.returncode == 0 and r.stdout.splitlines()[-1].endswith("(place 5)")
    assert _got(tmp_path, "slotstudio")["studio"] == {"auto_reopen": True, "place_id": 5, "universe_id": 6,
                                                      "never_place_ids": [11, 12]}
    # no place pulled: the reopen off, place and universe 0 (no earlier place stays allowed), a warning
    lay["slot_env"].write_text("FOUNDRY_URL=http://10.0.0.2:11435\n", encoding="utf-8")
    r, log = _setup(shell, tmp_path, lay, place_only=True)
    out = r.stdout.splitlines()
    assert r.returncode == 0 and out[-1] == "account-setup: studio place written for slotstudio (no place)", r.stdout
    # v0.181.354 (fix): -PlaceOnly's warning is a "place warning" (the coordinator keeps it apart
    # from the setup's own "warning:" lines), and never also in the setup's form
    warn = [x for x in out if "router settings" in x]
    assert len(warn) == 1 and warn[0].startswith(
        "account-setup: place warning: the slot's router settings ("), out
    assert "name no place yet: slotstudio's Studio reopen and Studio gates stay off" in warn[0]
    assert not [x for x in out if x.startswith("account-setup: warning:")], out
    assert _got(tmp_path, "slotstudio") == {"studio": {"auto_reopen": False, "place_id": 0, "universe_id": 0,
                                                       "never_place_ids": []}}


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_place_only_refusals(tmp_path, shell):
    lay = _layout(tmp_path)
    # the write fails: named
    r, log = _setup(shell, tmp_path, lay, place_only=True, studio_rc=1)
    assert r.returncode == 1 and r.stdout.splitlines()[-1].startswith(
        "account-setup: FAIL writing slotstudio's client settings failed (exit 1;"), r.stdout
    # the Studio account disabled, or not the one recorded: refused before anything is written
    r, log = _setup(shell, tmp_path, lay, place_only=True, disabled=(STUDIO_SID,))
    assert r.returncode == 1 and "slotstudio is disabled" in r.stdout and log == []
    r, log = _setup(shell, tmp_path, lay, place_only=True,
                    sids={"slotlanes": LANES_SID, "slotstudio": "S-1-5-21-1111-2222-3333-1999"})
    assert r.returncode == 1 and "is not the Studio account the installer set up" in r.stdout and log == []
    # one mode at a time
    r, log = _setup(shell, tmp_path, lay, place_only=True, if_due=True, mark=True)
    assert r.returncode == 1 and "each go alone" in r.stdout and log == []
    # a slot without a Studio account: nothing to write
    lay2 = _layout(tmp_path / "two", studio=False)
    r, log = _setup(shell, tmp_path, lay2, place_only=True)
    assert r.returncode == 1 and "accounts.json names no Studio account" in r.stdout and log == []


@needs_bash
def test_every_reseed_writes_the_studio_place_after_the_pull(slot, tmp_path):
    root, log = slot["root"], slot["log"]
    _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8") + "STUDIO_USER=slotstudio\n")
    lg = _posix(tmp_path / "logs")
    ps = _write(tmp_path / "fakeps-place", f"""#!/usr/bin/env bash
case "$*" in *" -Mirror "*|*" -WriteSlotKey"*) exec bash "$FAKE_PS_BASE" "$@" ;; esac
case "$*" in *" -PlaceOnly"*) echo place >> "{lg}/secrets.log"; exec bash "$FAKE_PS_BASE" "$@" ;; esac
echo setup >> "{lg}/secrets.log"
case "${{FAKE_SETUP:-none}}" in
    none) echo "account-setup: nothing due" ;;
    done) echo "account-setup: done" ;;
    fail) echo "account-setup: FAIL a test"; exit 1 ;;
esac
""")
    env = {"FOUNDRY_POWERSHELL": _posix(ps)}
    for mode in ("none", "done"):
        r = slot["run"]("reseed", "--project", "other", "--game", "Crash", FAKE_SETUP=mode, **env)
        assert r.returncode == 0, r.stdout + r.stderr
        # after the pull and the setup, whatever the mark said
        assert log("secrets.log") == ["secrets other", "setup", "place"], mode
        assert log("place.log") == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                                    f"{slot['env']['FOUNDRY_ACCOUNT_SETUP']} -Root {_posix(root)} -PlaceOnly"]
        out = r.stdout.splitlines()
        assert out[-2:] == ["account-setup: studio place written for slotstudio (place 4242)",
                            "reseed: ok project=other game=Crash"], out
    # its failure fails the reseed, naming it
    r = slot["run"]("reseed", "--project", "other", "--game", "Crash", FAKE_PLACE="fail", **env)
    assert r.returncode == 1 and r.stderr.strip() == (
        "foundry-slot: slotstudio's Studio place was not written (account-setup rc 1: account-setup: FAIL "
        "writing slotstudio's client settings failed (exit 1)); its Studio reopens stay on the place it had "
        "until the next reseed writes it"), r.stderr
    assert "reseed: ok" not in r.stdout
    # a failed setup: no place written
    log("secrets.log"); log("place.log")
    r = slot["run"]("reseed", "--project", "other", "--game", "Crash", FAKE_SETUP="fail", **env)
    assert r.returncode == 1 and not log("place.log")
    # no Studio account: never run
    _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8").replace("STUDIO_USER=slotstudio\n", ""))
    log("secrets.log")
    r = slot["run"]("reseed", "--project", "other", "--game", "Crash", **env)
    assert r.returncode == 0 and not log("place.log") and log("secrets.log") == ["secrets other"]


# ------------------------------------------------------------------ fix round 1 (v0.181.354)

PLACE_WARN = ("account-setup: place warning: the slot's router settings (C:\\Users\\admin\\.config\\foundry-slot"
              "\\slot.env) name no place yet: slotstudio's Studio reopen and Studio gates stay off (set the "
              "slot's place on Access -> Machines; the next reseed's checkout reopens Studio)")


@needs_bash
def test_fix354_place_warnings_are_passed_on_as_they_are(slot, tmp_path):
    """-PlaceOnly's "account-setup: place warning: ..." lines reach the coordinator unchanged (it
    keeps them apart from the setup's "account-setup: warning: ..." lines), a CR taken off."""
    root = slot["root"]
    _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8") + "STUDIO_USER=slotstudio\n")
    sq = "'" + PLACE_WARN.replace("'", "'\\''") + "'"      # one bash single-quoted word
    ps = _write(tmp_path / "fakeps-placewarn", """#!/usr/bin/env bash
case "$*" in *" -Mirror "*|*" -WriteSlotKey"*) exec bash "$FAKE_PS_BASE" "$@" ;; esac
case "$*" in
    *" -PlaceOnly"*)
        echo "account-setup: the installer's record of slotlanes and slotstudio read from C:\\\\Foundry"
        printf '%s\\r\\n' PLACE_WARN_WORD
        echo "account-setup: studio place written for slotstudio (no place)" ;;
    *) echo "account-setup: warning: git was not found"; echo "account-setup: done" ;;
esac
""".replace("PLACE_WARN_WORD", sq))
    r = slot["run"]("reseed", "--project", "other", "--game", "Crash", FOUNDRY_POWERSHELL=_posix(ps))
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout.splitlines()
    assert PLACE_WARN in out, out
    # the setup's own warning keeps its form; each line once, in order
    assert out.count("account-setup: warning: git was not found") == 1
    assert out.index("account-setup: warning: git was not found") < out.index(PLACE_WARN) \
        < out.index("account-setup: studio place written for slotstudio (no place)")
    assert out[-1] == "reseed: ok project=other game=Crash"


def _keys_ps(tmp_path):
    lg = _posix(tmp_path / "logs")
    return _write(tmp_path / "fakeps-keys-fix", f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{lg}/keys_args.log"
echo setup >> "{lg}/secrets.log"
echo "account-setup: keys done"
""")


@needs_bash
def test_fix354_lane_keys_never_waits_for_the_slot_lock(slot, tmp_path):
    """A held slot lock is busy at once (exit 3, no 300 s wait: the coordinator's call waits 120 s
    and must never leave it running on); a lock a dead holder left is still taken."""
    root, log = slot["root"], slot["log"]
    env = {"FOUNDRY_POWERSHELL": _posix(_keys_ps(tmp_path)), "FOUNDRY_SLOT_LOCK_WAIT": "300"}
    lock = root / ".slot.lock.d"
    lock.mkdir()
    (lock / "owner").write_text("gate", encoding="utf-8")
    t0 = time.monotonic()
    r = slot["run"]("lane-keys", **env)
    took = time.monotonic() - t0
    assert r.returncode == 3 and r.stdout.strip() == "busy: the slot lock is held", r.stdout + r.stderr
    assert took < 60, took
    # never taken from its holder; nothing pulled or written
    assert (lock / "owner").read_text(encoding="utf-8") == "gate"
    assert not log("secrets.log") and not log("keys_args.log")
    # busy (a gate of the admin's): at once too, the lock given back
    (lock / "owner").unlink()
    lock.rmdir()
    t0 = time.monotonic()
    r = slot["run"]("lane-keys", FAKE_BUSY="0", **env)
    assert r.returncode == 3 and r.stdout.startswith("busy: running on the slot: "), r.stdout + r.stderr
    assert time.monotonic() - t0 < 60
    assert not lock.exists() and not log("secrets.log") and not log("keys_args.log")
    # a lock untouched for over 15 minutes (its holder died): taken, the keys written, given back
    lock.mkdir()
    (lock / "owner").write_text("dead", encoding="utf-8")
    old = time.time() - 2000
    os.utime(lock, (old, old))
    r = slot["run"]("lane-keys", **env)
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "lane-keys: done", r.stdout + r.stderr
    assert log("secrets.log") == ["secrets crash", "setup"]
    assert not [x.name for x in root.iterdir() if x.name.startswith(".slot.lock.d")]


@needs_bash
def test_fix354_a_root_with_a_trailing_slash_gives_plain_paths(slot, tmp_path):
    """--root C:/Foundry/studio-slot/ is the same root: the new mirror's path given to
    account-setup.ps1 -Mirror (it takes only <root>\\<Game>.git) and every -Root have no double
    or trailing slash."""
    root, log = slot["root"], slot["log"]
    given = _posix(root) + "/"
    r = slot["run"]("reseed", "--root", given, "--project", "other", "--game", "Other")
    assert r.returncode == 0, r.stdout + r.stderr
    assert log("mirror.log") == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                                 f"{slot['env']['FOUNDRY_ACCOUNT_SETUP']} -Root {_posix(root)} "
                                 f"-Mirror {_posix(root)}/Other.git"]
    assert (f"made the game mirror {_posix(root)}/Other.git (closed to other accounts: administrators, "
            "SYSTEM; slotlanes reads)") in r.stdout
    assert "//" not in r.stdout.replace("http://", "")
    assert (root / "Other.git" / "HEAD").exists()
    # its failure removes the mirror by the same path
    (root / "state" / ".reseeded").unlink()
    r = slot["run"]("reseed", "--root", given, "--project", "third", "--game", "Third", FAKE_MIRROR="fail")
    assert r.returncode == 1 and f"the new game mirror {_posix(root)}/Third.git could not" in r.stderr, r.stderr
    assert not (root / "Third.git").exists() and len(log("mirror.log")) == 1
    # lane-keys: the same -Root
    log("secrets.log")
    r = slot["run"]("lane-keys", "--root", given, FOUNDRY_POWERSHELL=_posix(_keys_ps(tmp_path)))
    assert r.returncode == 0, r.stdout + r.stderr
    assert log("keys_args.log") == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                                    f"{slot['env']['FOUNDRY_ACCOUNT_SETUP']} -Root {_posix(root)} -KeysOnly"]


@needs_bash
def test_fix354_a_full_reset_that_removed_the_mirror_closes_the_new_one_with_the_script(slot, tmp_path):
    """A full reset (--signout without --studio-only) removes every game mirror, so a mirror that
    was there before the reseed is made again after the reset: account-setup.ps1 -Mirror gets the
    script's real path (never an empty -File), checked before anything changes."""
    root, log = slot["root"], slot["log"]
    _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8") + "STUDIO_USER=slotstudio\n")
    lg = _posix(tmp_path / "logs")
    mirror = _posix(root / "Other.git")
    # the stand-in reset removes the game mirror as the real full reset does (not with -StudioOnly)
    ps = _write(tmp_path / "fakeps-fullreset", f'''#!/usr/bin/env bash
case "$*" in
    *" -WriteSlotKey"*|*" -Mirror "*|*" -PlaceOnly"*) exec bash "$FAKE_PS_BASE" "$@" ;;
    *" -IfDue"*) echo "account-setup: nothing due"; exit 0 ;;
esac
printf '%s\\n' "$*" >> "{lg}/ps_args.log"
IFS= read -r a; IFS= read -r b
case " $* " in *" -StudioOnly "*) ;; *) rm -rf "{mirror}" ;; esac
echo "studio password: set for slotstudio (attempt $b)"
echo "studio-reset: signed out"
''')
    env = {"FOUNDRY_POWERSHELL": _posix(ps), "FOUNDRY_STUDIO_RESET": _posix(WIN_DIR / "studio-reset.ps1")}
    subprocess.run(["git", "init", "-q", "--bare", str(root / "Other.git")], check=True)
    r = slot["run"]("reseed", "--project", "other", "--game", "Other", "--signout",
                    _input=f"{PW}\n{ATT}\n-\n", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(log("ps_args.log")) == 1                      # the reset ran (and removed it)
    assert log("mirror.log") == [f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
                                 f"{slot['env']['FOUNDRY_ACCOUNT_SETUP']} -Root {_posix(root)} "
                                 f"-Mirror {mirror}"]
    assert (root / "Other.git" / "HEAD").exists()
    assert (f"made the game mirror {mirror} (closed to other accounts: administrators, "
            "SYSTEM; slotlanes reads)") in r.stdout
    assert r.stdout.splitlines()[-1] == "reseed: ok project=other game=Other"
    # --studio-only keeps the mirrors: nothing made, -Mirror never called
    (root / "state" / ".reseeded").unlink()
    r = slot["run"]("reseed", "--project", "other", "--game", "Other", "--signout", "--studio-only",
                    _input=f"{PW}\n{ATT}\n-\n", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(log("ps_args.log")) == 1 and not log("mirror.log")
    assert (root / "Other.git" / "HEAD").exists()
    # no account-setup.ps1: a full reseed is refused before anything changes, the mirror there
    (root / "state" / ".reseeded").unlink()
    before = (root / "slot.env").read_text(encoding="utf-8")
    log("secrets.log")
    r = slot["run"]("reseed", "--project", "third", "--game", "Other", "--signout",
                    _input=f"{PW}\n{ATT}\n-\n", FOUNDRY_ACCOUNT_SETUP=_posix(tmp_path / "none.ps1"), **env)
    assert r.returncode == 1 and "none.ps1" in r.stderr and "install\\slot.ps1" in r.stderr, r.stderr
    assert not log("ps_args.log") and not log("mirror.log") and not log("secrets.log")
    assert (root / "Other.git" / "HEAD").exists() and not (root / "state" / ".reseeded").exists()
    assert (root / "slot.env").read_text(encoding="utf-8") == before
    assert not (root / ".slot.lock.d").exists()
    assert PW not in r.stdout + r.stderr
