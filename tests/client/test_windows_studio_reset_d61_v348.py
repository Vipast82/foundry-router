"""v0.181.348 (D61): `foundry-slot reseed --signout` on a Windows slot resets its Studio account.

foundry-slot runs here for real under Git bash, with a stand-in for PowerShell (never the real
studio-reset.ps1: it would change an account). The new password is the first line of standard
input: foundry-slot reads it before anything else, hands it to the reset on the reset's own
standard input (bash's printf: on no command line) and never prints it. The reset runs under
the slot lock, only when the slot is idle, and before the project changes; a failed reset
changes nothing else and says the account stays disabled."""
import os
from pathlib import Path

from tests.client.test_windows_foundry_slot_w3a_v346 import (  # noqa: F401
    WIN_DIR, _posix, _write, needs_bash, relay, slot)

PW = "Abcd-Efgh-2345-Jkmn-Pqrs"
# v0.181.354 (D62 part 2): standard input's second line is the coordinator's attempt id, the
# third the slot's new key or "-"; the reset's password line names the attempt (C-5)
ATT = "0123456789abcdef"
IN = PW + "\n" + ATT + "\n-\n"
SET = "studio password: set for slotstudio (attempt 0123456789abcdef)"


def _studio(slot, tmp_path, mode="ok"):
    root = slot["root"]
    env = (root / "slot.env").read_text(encoding="utf-8")
    _write(root / "slot.env", env + "STUDIO_USER=slotstudio\n")
    lg = _posix(tmp_path / "logs")
    # v0.181.353 (D62): the reseed then runs account-setup.ps1 -IfDue (nothing due here: its
    # own tests are tests/client/test_account_setup_d62_v353.py)
    # v0.181.354 (D62): a new mirror's permissions and the slot key go to the fixture's stand-in
    ps = _write(tmp_path / "fakeps", f'''#!/usr/bin/env bash
case "$*" in *" -Mirror "*|*" -WriteSlotKey"*|*" -PlaceOnly"*) exec bash "$FAKE_PS_BASE" "$@" ;; esac
case "$*" in *account-setup.ps1*) printf '%s\\n' "$*" >> "{lg}/setup_args.log"; echo "account-setup: nothing due"; exit 0 ;; esac
printf '%s\\n' "$*" >> "{lg}/ps_args.log"
IFS= read -r line; IFS= read -r att; printf '%s\\n%s\\n' "$line" "$att" > "{lg}/ps_stdin.txt"
case "${{FAKE_RESET:-ok}}" in
    before) echo "studio-reset: FAIL slotstudio is an administrator: a reset of it would change nothing"; exit 1 ;;
    waiting) echo "studio-reset: FAIL an earlier reset still runs on this slot after 10 minutes: the next try waits for it again"; exit 1 ;;
esac
echo "studio-reset: disabled slotstudio (it stays so if anything below fails)"
case "${{FAKE_RESET:-ok}}" in
    early) echo "studio-reset: FAIL 2 process(es) of slotstudio still run after its logoff"; exit 1 ;;
esac
echo "studio-reset: disabled slotlanes (it stays so if anything below fails)"
case "${{FAKE_RESET:-ok}}" in
    late) echo "{SET}"; echo "studio-reset: FAIL icacls C:\\Foundry\\lanes /deny exited 5"; exit 1 ;;
esac
echo "{SET}"
echo "studio-reset: removed C:\\Users\\slotstudio\\AppData\\Local\\Roblox\\LocalStorage"
echo "studio-reset: signed out"
''')
    return {"FOUNDRY_POWERSHELL": _posix(ps), "FOUNDRY_STUDIO_RESET": _posix(WIN_DIR / "studio-reset.ps1"),
            "FOUNDRY_ACCOUNT_SETUP": _posix(WIN_DIR / "account-setup.ps1")}


def _read(p: Path):
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


@needs_bash
def test_the_reset_gets_the_password_on_stdin_only(slot, tmp_path):
    env = _studio(slot, tmp_path)
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN, **env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout.splitlines()
    assert SET in out and "studio-reset: signed out" in out
    assert "reseed: slotstudio signed out (its password reset, its Roblox sign-in removed)" in out
    assert PW not in r.stdout + r.stderr
    logs = tmp_path / "logs"
    assert _read(logs / "ps_stdin.txt") == [PW, ATT]
    args = _read(logs / "ps_args.log")
    assert len(args) == 1 and PW not in args[0]
    assert args[0].startswith("-NoProfile -NonInteractive -ExecutionPolicy Bypass -File ")
    assert args[0].endswith("studio-reset.ps1 -Account slotstudio -LanesUser slotlanes -Root "
                            + _posix(slot["root"]))
    # then the reseed as before: the project changed
    env_file = (slot["root"] / "slot.env").read_text(encoding="utf-8")
    assert "SLOT_PROJECT=other" in env_file


@needs_bash
def test_a_failed_reset_changes_nothing_else(slot, tmp_path):
    env = _studio(slot, tmp_path)
    before = (slot["root"] / "slot.env").read_text(encoding="utf-8")
    for mode, set_line, off in (("early", False, "slotstudio"),
                                ("late", True, "slotstudio slotlanes")):
        r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN,
                        FAKE_RESET=mode, **env)
        assert r.returncode == 1, r.stdout + r.stderr
        assert (SET in r.stdout.splitlines()) is set_line
        # it names exactly the accounts the reset disabled
        assert "was not reset" in r.stderr, r.stderr
        assert r.stderr.rstrip().endswith("disabled until a reset completes: " + off), r.stderr
        assert "FAIL" in r.stderr and PW not in r.stdout + r.stderr
        assert (slot["root"] / "slot.env").read_text(encoding="utf-8") == before
        assert not (slot["root"] / "state" / ".reseeded").exists()
    # refused before it disabled anything: the message says it was not changed
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN,
                    FAKE_RESET="before", **env)
    assert r.returncode == 1 and "it was not changed" in r.stderr and "disabled until" not in r.stderr
    # what the pull needs is checked before the reset runs
    root = slot["root"]
    _write(root / "slot.env", "".join(x + "\n" for x in before.splitlines()
                                      if not x.startswith("FOUNDRY_URL=")))
    (tmp_path / "logs" / "ps_args.log").unlink(missing_ok=True)
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN, **env)
    assert r.returncode == 1 and "names no router (FOUNDRY_URL)" in r.stderr
    assert not (tmp_path / "logs" / "ps_args.log").exists()


@needs_bash
def test_the_reset_needs_its_password_its_account_and_its_script(slot, tmp_path):
    env = _studio(slot, tmp_path)
    for bad in ("", "short\n", "has space in it 1234\n", "x" * 65 + "\n"):
        r = slot["run"]("reseed", "--project", "other", "--signout", _input=bad, **env)
        assert r.returncode == 2 and "needs the new password on standard input" in r.stderr
    # --signout is the reseed's only, --studio-only the reseed --signout's
    r = slot["run"]("doctor", "--signout", _input=IN, **env)
    assert r.returncode == 2 and "--signout is for reseed" in r.stderr
    r = slot["run"]("reseed", "--project", "other", "--studio-only", **env)
    assert r.returncode == 2 and "--studio-only is for reseed --signout" in r.stderr
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN,
                    **{**env, "FOUNDRY_STUDIO_RESET": _posix(tmp_path / "none.ps1")})
    assert r.returncode == 1 and "install\\slot.ps1 on this slot again (v0.181.348" in r.stderr
    root = slot["root"]
    _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8")
           .replace("STUDIO_USER=slotstudio\n", ""))
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN, **env)
    assert r.returncode == 1 and "names no Studio account (STUDIO_USER)" in r.stderr
    assert not (tmp_path / "logs" / "ps_args.log").exists()
    _write(root / "slot.env", (root / "slot.env").read_text(encoding="utf-8")
           + "STUDIO_USER=bad name\n")
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN, **env)
    assert r.returncode == 1 and "STUDIO_USER is not an account name" in r.stderr


@needs_bash
def test_a_busy_slot_is_not_reset(slot, tmp_path):
    env = _studio(slot, tmp_path)
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN,
                    FAKE_BUSY="0", **env)
    assert r.returncode == 3 and r.stdout.startswith("busy: ")
    assert not (tmp_path / "logs" / "ps_args.log").exists()
    assert not (slot["root"] / ".slot.lock.d").exists()          # the lock is let go


@needs_bash
def test_a_reseed_without_signout_never_runs_the_reset(slot, tmp_path):
    env = _studio(slot, tmp_path)
    r = slot["run"]("reseed", "--project", "other", _input=IN, **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (tmp_path / "logs" / "ps_args.log").exists() and "signed out" not in r.stdout


@needs_bash
def test_a_reset_of_the_same_owner_again_is_the_studio_account_only(slot, tmp_path):
    env = _studio(slot, tmp_path)
    r = slot["run"]("reseed", "--project", "other", "--signout", "--studio-only",
                    _input=IN, **env)
    assert r.returncode == 0, r.stdout + r.stderr
    args = _read(tmp_path / "logs" / "ps_args.log")
    assert len(args) == 1 and args[0].endswith(" -Root " + _posix(slot["root"]) + " -StudioOnly")
    # an earlier reset still running: it may have disabled both accounts
    r = slot["run"]("reseed", "--project", "other", "--signout", _input=IN,
                    FAKE_RESET="waiting", **env)
    assert r.returncode == 1 and "an earlier reset still runs and may have disabled it" in r.stderr
