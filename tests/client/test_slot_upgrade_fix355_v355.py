"""v0.181.355 (slot upgrade), fix round 1: the slot side.

- F1: a task named "Foundry slot upgrade" counts as the upgrade's only when it runs as this
  administrator (its SID), by S4U at the highest run level, with exactly the one action -Start
  gives it. Any other is no upgrade that runs; -Start removes it, registers a new task (never
  -Force) and notes it in the record and the run's log.
- F3/F5: the upgrade's busy marker (<root>/studio-slot/slot-busy.upgrade): -Start writes it before
  the task, the run renews it and removes it at its end; every busy check of foundry-slot says
  "upgrade runs", except the installer's own idle check under that upgrade
  (FOUNDRY_SLOT_UPGRADE_MARK); every form of reseed refuses with "busy: upgrade runs" while
  slot-upgrade.ps1 -Check says one runs.
- F8: upgrade.json is moved over the old one in one step (never removed first).
- F10: the run waits for the installer itself, not for every process it started.

slot-upgrade.ps1 runs with -File under pwsh and Windows PowerShell 5.1 with the stand-ins of
tests/client/test_slot_upgrade_v355.py (every task cmdlet and icacls replaced and recorded; the
SID check is the real one, against this account); foundry-slot under Git bash with stand-ins.
"""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.client.test_slot_upgrade_v355 import (  # noqa: F401
    SCRIPT, SHELLS, TASK, _fake_proc, _fake_ps, _iso, _last, fs, needs_ps, up)
from tests.client.test_windows_foundry_slot_w3a_v346 import (  # noqa: F401
    BASH, ROOT, WIN_DIR, _posix, _write, needs_bash, relay)
from tests.client.test_windows_w4_v349 import w4  # noqa: F401

NOTE = f"a task '{TASK}' not made by the administrator was removed"


def _mark(p: Path) -> dict:
    return dict(x.split("=", 1) for x in p.read_text(encoding="utf-8").splitlines() if "=" in x)


def _kill(pid_file: Path):
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


# ------------------------------------------------------------------ F1: whose task it is

def test_the_task_is_registered_afresh_never_forced():
    s = SCRIPT.read_text(encoding="utf-8")
    reg = [x for x in s.splitlines() if "Register-ScheduledTask " in x and not x.lstrip().startswith("#")]
    assert len(reg) == 1 and "-Force" not in reg[0], reg
    start = s[s.index("function Start-Upgrade"):s.index("function Read-SlotAccounts")]
    # every task by the name removed first, then the new one
    assert start.index("Remove-UpgradeTask") < start.index("Register-UpgradeTask $Shell (Get-TaskArguments)")
    # the state of a running upgrade comes only from a task that is ours
    st = s[s.index("function Get-UpgradeTaskState"):s.index("function Register-UpgradeTask")]
    assert "if (Test-OurTask $t)" in st


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_task_another_account_made_is_no_upgrade_that_runs(up, shell):
    run = up["run"]
    # ours, running: an upgrade runs (also with its program quoted)
    for odd in ("", "quoted"):
        r, rec, _ = run(shell, "-Check", UP_TASK_STATE="Running", UP_FOREIGN=odd)
        assert r.returncode == 0 and re.fullmatch(r"upgrade: running since \S+Z", _last(r)), (odd, r.stdout + r.stderr)
    # one part not ours: another account's task, even running, is no upgrade
    for odd in ("user", "nouser", "logon", "level", "exe", "args", "two", "noprincipal"):
        r, rec, _ = run(shell, "-Check", UP_TASK_STATE="Running", UP_FOREIGN=odd)
        assert r.returncode == 0 and _last(r) == "upgrade: may start", (odd, r.stdout + r.stderr)
    # a run that stopped part way stays failed while only a foreign task "runs"
    old = _iso(-7300)
    up["record"]({"state": "running", "from": "0.181.354", "at": old})
    r, _, _ = run(shell, "-Status", UP_TASK_STATE="Running", UP_FOREIGN="user")
    assert r.stdout.strip() == f"upgrade: failed {old}: stopped part way", r.stdout + r.stderr
    r, _, _ = run(shell, "-Status", UP_TASK_STATE="Running")
    assert r.stdout.strip() == f"upgrade: running {old}", r.stdout + r.stderr


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_start_removes_a_foreign_task_and_notes_it(up, shell):
    run, base, slot = up["run"], up["base"], up["slot"]
    r, rec, _ = run(shell, "-Start", UP_TASK_STATE="Running", UP_FOREIGN="user")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [x for x in r.stdout.splitlines() if x.strip()] == [f"upgrade: note: {NOTE}", "upgrade: started"]
    d = up["read_record"]()
    assert list(d) == ["state", "from", "at", "note"] and d["note"] == NOTE and d["state"] == "started"
    tasks = [x for x in rec if x.startswith(("unregister", "register", "start"))]
    assert tasks == [f"unregister \\{TASK}", f"register \\{TASK}|act|prin|set|False", f"start \\{TASK}"], rec
    # the task's run names it at the head of its log
    up["sj"]()
    r, rec, got = run(shell)
    assert r.returncode == 0, r.stdout + r.stderr
    log = (slot / "upgrade.log").read_text(encoding="utf-8").splitlines()
    assert log[0] == f"slot-upgrade: {NOTE} before this run"
    assert log[1] == "Foundry Studio slot installer (Windows, lanes)"
    assert up["read_record"]()["state"] == "ok"
    # ours (not running, left by a run that died): removed and registered again, no note
    up["record"](None)
    r, rec, _ = run(shell, "-Start", UP_TASK_STATE="Ready")
    assert [x for x in r.stdout.splitlines() if x.strip()] == ["upgrade: started"], r.stdout
    assert "note" not in up["read_record"]()
    assert [x for x in rec if x.startswith(("unregister", "register"))] == [
        f"unregister \\{TASK}", f"register \\{TASK}|act|prin|set|False"]
    # one made between the removal and the registration fails the start (never updated in place)
    up["record"](None)
    r, rec, _ = run(shell, "-Start", UP_REGISTER_FAIL="Cannot create a file when that file already exists.")
    assert r.returncode == 1 and _last(r) == (f"upgrade: FAIL the task '{TASK}' did not start (Cannot create a file "
                                             "when that file already exists.)"), r.stdout
    assert up["read_record"]()["state"] == "failed"


# ------------------------------------------------------------------ F3: the busy marker (the script)

@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_start_writes_the_busy_marker_before_the_task(up, shell):
    run, slot, tmp = up["run"], up["slot"], up["tmp"]
    copy = tmp / "mark-at-register.txt"
    t0 = int(time.time())
    r, rec, _ = run(shell, "-Start", UP_MARK_COPY=str(copy))
    assert r.returncode == 0 and _last(r) == "upgrade: started", r.stdout + r.stderr
    m = _mark(slot / "slot-busy.upgrade")
    assert m["by"] == "upgrade runs" and re.fullmatch(r"start-[0-9a-f]{32}", m["owner"]), m
    assert t0 + 420 - 5 <= int(m["until"]) <= int(time.time()) + 420 + 5
    # there already when the task was registered
    assert copy.read_text(encoding="utf-8") == (slot / "slot-busy.upgrade").read_text(encoding="utf-8")
    assert not list(slot.glob(".slot-busy.upgrade.*"))
    # a task that does not start: the marker goes again
    up["record"](None)
    r, rec, _ = run(shell, "-Start", UP_START_FAIL="The service is not available")
    assert r.returncode == 1 and not (slot / "slot-busy.upgrade").exists(), r.stdout
    # one that runs already: nothing written
    up["record"]({"state": "running", "from": "0.181.354", "at": _iso(-60)})
    r, rec, _ = run(shell, "-Start", UP_TASK_STATE="Running")
    assert _last(r).startswith("upgrade: running since ") and not (slot / "slot-busy.upgrade").exists()


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_run_renews_the_marker_gives_the_installer_its_owner_and_removes_it(up, shell):
    run, slot = up["run"], up["slot"]
    up["sj"]()
    up["record"]({"state": "started", "from": "0.181.354", "at": _iso(-30)})
    _write(slot / "slot-busy.upgrade", "until=1\nby=upgrade runs\nowner=start-x\n")
    t0 = int(time.time())
    r, rec, got = run(shell, FOUNDRY_UPGRADE_MARK_BEAT="1", UP_FAKE_SLEEP_MS="3500")
    assert r.returncode == 0, r.stdout + r.stderr
    m1 = dict(x.split("=", 1) for x in got["mark1"].splitlines() if "=" in x)
    m2 = dict(x.split("=", 1) for x in got["mark2"].splitlines() if "=" in x)
    assert m1["by"] == "upgrade runs" and re.fullmatch(r"run-[0-9a-f]{32}", m1["owner"]), got
    assert got["mark_env"] == m1["owner"] == m2["owner"]
    assert t0 + 600 - 5 <= int(m1["until"]) <= int(time.time()) + 600 + 5
    assert int(m2["until"]) >= int(m1["until"]) + 2, (m1, m2)        # renewed while it ran
    assert not (slot / "slot-busy.upgrade").exists()                   # gone at its end
    assert not list(slot.glob(".slot-busy.upgrade.*"))
    # a run that fails before the installer: the marker goes too
    (slot / "slot.json").unlink()
    r, rec, got = run(shell)
    assert r.returncode == 1 and got is None and not (slot / "slot-busy.upgrade").exists()


# ------------------------------------------------------------------ F3/F5: foundry-slot

def _marker(root: Path, owner: str = "run-abc", name: str = "slot-busy.upgrade", by: str = "upgrade runs"):
    _write(root / name, f"until={int(time.time()) + 600}\nby={by}\nowner={owner}\n")


@needs_bash
def test_the_upgrades_marker_makes_every_busy_check_say_so(fs):
    root, log = fs["root"], fs["log"]
    _marker(root)
    r = fs["run"]("idle")
    assert r.returncode == 1 and re.fullmatch(r"busy: upgrade runs \(until \d\d:\d\d\)", r.stdout.strip()), r.stdout
    r = fs["run"]("status")
    assert re.fullmatch(r"busy: upgrade runs \(until \d\d:\d\d\)", r.stdout.splitlines()[-1]), r.stdout
    log("ps.log")
    r = fs["run"]("upgrade")
    assert r.returncode == 3 and re.fullmatch(r"upgrade: busy upgrade runs \(until \d\d:\d\d\)", r.stdout.strip())
    assert not [x for x in log("ps.log") if x.endswith("-Start")]
    # the installer's own idle check under that upgrade: its marker skipped, nothing else
    r = fs["run"]("idle", FOUNDRY_SLOT_UPGRADE_MARK="run-abc")
    assert r.returncode == 0 and r.stdout.strip() == "idle", r.stdout + r.stderr
    r = fs["run"]("idle", FOUNDRY_SLOT_UPGRADE_MARK="run-other")
    assert r.returncode == 1 and "upgrade runs" in r.stdout
    _marker(root, owner="run-abc", name="slot-busy.gate.t-1-1", by="gate t")
    r = fs["run"]("idle", FOUNDRY_SLOT_UPGRADE_MARK="run-abc")
    assert r.returncode == 1 and r.stdout.startswith("busy: gate t (until "), r.stdout
    (root / "slot-busy.gate.t-1-1").unlink()
    # an empty owner never matches an unset or empty mark
    _marker(root, owner="")
    r = fs["run"]("idle", FOUNDRY_SLOT_UPGRADE_MARK="")
    assert r.returncode == 1 and "upgrade runs" in r.stdout


def _reseed_env(w4, tmp_path, **extra):
    root, base = w4["root"], w4["base"]
    (tmp_path / "logs").mkdir(exist_ok=True)
    (base / "bin" / "slot-upgrade.ps1").write_text("# stand-in: the fake PowerShell answers\n", encoding="utf-8")
    stand = {}
    for name in ("account-setup.ps1", "studio-reset.ps1", "slot-secrets"):
        stand[name] = _write(tmp_path / ("standin-" + name), "# stand-in\n")
    env = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
    env.update({"FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_SLOT_BASE": _posix(base),
                "FOUNDRY_SLOT_BIN": _posix(base / "bin"), "FOUNDRY_DIR": _posix(ROOT),
                "FOUNDRY_PY": _posix(sys.executable), "FOUNDRY_SLOT_PROC": _posix(_fake_proc(tmp_path)),
                "FOUNDRY_POWERSHELL": _posix(_fake_ps(tmp_path, root)),
                "FOUNDRY_ACCOUNT_SETUP": _posix(stand["account-setup.ps1"]),
                "FOUNDRY_STUDIO_RESET": _posix(stand["studio-reset.ps1"]),
                "FOUNDRY_SLOT_SECRETS": _posix(stand["slot-secrets"]),
                "FOUNDRY_SLOT_LOCK_WAIT": "2", "HOME": _posix(tmp_path / "home")})
    env.update(extra)
    return env


def _reseed(env, *args, stdin=""):
    return subprocess.run([BASH, str(WIN_DIR / "foundry-slot"), "reseed", "--project", "crash", *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240,
                          env=env, input=stdin)


FORMS = [((), ""),
         (("--signout",), "Abcdefghijklmnop1234\n0123456789abcdef\nKEYKEYKEYKEYKEYKEYKEYKEY_1\n"),
         (("--signout", "--studio-only"), "Abcdefghijklmnop1234\n0123456789abcdef\n-\n")]


@needs_bash
@pytest.mark.parametrize("args,stdin", FORMS)
def test_every_reseed_refuses_while_an_upgrade_runs(w4, tmp_path, args, stdin):
    root = w4["root"]
    logs = tmp_path / "logs"
    env = _reseed_env(w4, tmp_path, FAKE_CHECK=r"upgrade: running since 2026-12-18T09:00:00Z\r\n")
    r = _reseed(env, *args, stdin=stdin)
    assert r.returncode == 3 and r.stdout.splitlines() == ["busy: upgrade runs"], r.stdout + r.stderr
    calls = (logs / "ps.log").read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1 and calls[0].endswith(f"-File {_posix(w4['base'] / 'bin' / 'slot-upgrade.ps1')} "
                                                 f"-Root {_posix(w4['base'])} -Check"), calls
    # refused before the lock and before anything else (no busy check, no reset)
    assert not (root / ".slot.lock.d").exists() and not (logs / "proc.log").exists()
    (logs / "ps.log").unlink()
    # none runs: the reseed goes on to its own busy check under the lock
    env = _reseed_env(w4, tmp_path, FAKE_BUSY="0")
    r = _reseed(env, *args, stdin=stdin)
    assert r.returncode == 3 and r.stdout.splitlines()[-1].startswith("busy: running on the slot: "), r.stdout + r.stderr
    assert (logs / "ps.log").read_text(encoding="utf-8").splitlines()[0].endswith(" -Check")
    # an answer that is not "running since" (unelevated, an error): left to the marker and the lock
    (logs / "ps.log").unlink()
    _marker(root)
    env = _reseed_env(w4, tmp_path, FAKE_CHECK=r"upgrade: FAIL not the administrator\n", FAKE_CHECK_RC="1")
    r = _reseed(env, *args, stdin=stdin)
    assert r.returncode == 3 and r.stdout.splitlines()[-1].startswith("busy: upgrade runs (until "), r.stdout
    # a slot without slot-upgrade.ps1: no upgrade to wait for, no PowerShell asked
    (root / "slot-busy.upgrade").unlink()
    (logs / "ps.log").unlink()
    (w4["base"] / "bin" / "slot-upgrade.ps1").unlink()
    env["FAKE_BUSY"] = "0"
    r = _reseed(env, *args, stdin=stdin)
    assert r.returncode == 3 and r.stdout.splitlines()[-1].startswith("busy: running on the slot: "), r.stdout
    assert not (logs / "ps.log").exists()


@needs_bash
@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_installers_idle_check_passes_under_its_own_upgrade(up, tmp_path, shell):
    """The task's run (stand-ins for the system), whose installer stand-in runs the real
    foundry-slot idle the way install/slot.ps1 does (bash -lc '<foundry-slot>' idle): idle
    under its own marker; any other foundry-slot sees the slot busy meanwhile."""
    run, base, slot = up["run"], up["base"], up["slot"]
    up["sj"]()
    up["record"]({"state": "started", "from": "0.181.354", "at": _iso(-30)})
    _write(slot / "slot.env", "FOUNDRY_SLOT=w\nSLOT_PROJECT=crash\nLANES_USER=slotlanes\nSTUDIO_USER=slotstudio\n")
    (tmp_path / "logs").mkdir(exist_ok=True)
    fs_env = {"FOUNDRY_SLOT_ROOT": _posix(slot), "FOUNDRY_SLOT_BASE": _posix(base),
              "FOUNDRY_SLOT_BIN": _posix(base / "bin"), "FOUNDRY_SLOT_PROC": _posix(_fake_proc(tmp_path)),
              "FOUNDRY_DIR": _posix(ROOT), "UP_BASH": BASH, "UP_FS": _posix(WIN_DIR / "foundry-slot")}
    r, rec, got = run(shell, **fs_env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert got["idle"].split()[-2:] == ["idle", "rc=0"], got
    assert "owner=" + got["mark_env"] in got["mark1"]
    # meanwhile, without the run's owner: busy
    _write(slot / "slot-busy.upgrade", got["mark1"])
    e = {**os.environ, **fs_env}
    e.pop("FOUNDRY_SLOT_UPGRADE_MARK", None)
    r2 = subprocess.run([BASH, str(WIN_DIR / "foundry-slot"), "idle"], capture_output=True, text=True, env=e, timeout=120)
    assert r2.returncode == 1 and r2.stdout.startswith("busy: upgrade runs (until "), r2.stdout + r2.stderr


# ------------------------------------------------------------------ F8: the record in one step

def test_the_record_is_moved_over_the_old_one():
    s = SCRIPT.read_text(encoding="utf-8")
    wp = s[s.index("function Write-Private"):s.index("function Write-Record")]
    assert "Move-Replace $tmp $Path" in wp
    assert "Remove-Item -LiteralPath $Path" not in wp and "[IO.File]::Move(" not in wp
    mv = s[s.index("function Move-Replace"):s.index("function Get-Epoch")]
    assert "MoveFileExW($From, $To, 9)" in mv and "File.Replace" in mv     # (named: why not it)
    assert "[IO.File]::Replace" not in s


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_reader_never_finds_the_record_missing(up, shell):
    run, slot = up["run"], up["slot"]
    up["sj"]()
    f = slot / "upgrade.json"
    up["record"]({"state": "started", "from": "0.181.354", "at": _iso(-30)})
    missing, stop = [], threading.Event()

    def watch():
        while not stop.is_set():
            if not os.path.exists(f):
                missing.append(time.time())
    t = threading.Thread(target=watch, daemon=True)
    t.start()
    try:
        for _ in range(2):
            r, _, _ = run(shell)          # writes "running", then "ok", over the old record
            assert r.returncode == 0, r.stdout + r.stderr
    finally:
        stop.set()
        t.join(10)
    assert missing == []
    assert up["read_record"]()["state"] == "ok"


# ------------------------------------------------------------------ F10: what the run waits for

def test_the_run_never_waits_with_start_process_wait():
    s = SCRIPT.read_text(encoding="utf-8")
    inst = s[s.index("function Invoke-Installer"):s.index("function Invoke-UpgradeRun")]
    sp = inst[inst.index("$p = Start-Process"):]
    sp = sp[:sp.index("\n", sp.index("-RedirectStandardInput"))]
    assert "-Wait" not in sp and "-PassThru" in sp
    assert inst.index("$null = $p.Handle") < inst.index("$p.WaitForExit()") < inst.index("$rc = $p.ExitCode")


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_run_waits_for_the_installer_not_for_what_it_started(up, tmp_path, shell):
    run = up["run"]
    up["sj"]()
    up["record"]({"state": "started", "from": "0.181.354", "at": _iso(-30)})
    pid = tmp_path / "child.pid"
    try:
        t0 = time.time()
        r, rec, got = run(shell, UP_FAKE_CHILD=str(pid), UP_FAKE_RC="0")
        took = time.time() - t0
        assert r.returncode == 0, r.stdout + r.stderr
        assert pid.exists() and took < 75, took           # its process sleeps 90 s
        d = up["read_record"]()
        assert (d["state"], d["rc"]) == ("ok", 0)
    finally:
        _kill(pid)
    # its exit code read through the kept handle
    pid.unlink(missing_ok=True)
    try:
        r, rec, got = run(shell, UP_FAKE_CHILD=str(pid), UP_FAKE_RC="7", UP_FAKE_RELEASE="")
        d = up["read_record"]()
        assert r.returncode == 1 and (d["state"], d["rc"]) == ("failed", 7), d
    finally:
        _kill(pid)


# ------------------------------------------------------------------ fix round 2

def test_the_add_type_block_turns_the_shared_warnings_off_and_no_progress_is_shown():
    s = SCRIPT.read_text(encoding="utf-8")
    at = s.index("Add-Type -TypeDefinition @\"\n")
    assert s[at:].split("\n")[1:3] == ["#pragma warning disable 169, 414, 649", "#pragma warning disable"]
    # no progress records on the console, set before anything runs
    pp = '$ProgressPreference = "SilentlyContinue"'
    assert s.count(pp) == 1 and s.index(pp) < s.index("function Out(") < s.index(MAIN_FLOW)


MAIN_FLOW = "# ------------------------------------------------------------------ the main flow"
NEVER = "the task never ran"


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_task_that_never_ran_holds_nothing_after_five_minutes(up, shell):
    """A record still "started" (its run never began) with no task of ours Running or Queued:
    within 5 minutes an upgrade that runs; after them failed "the task never ran (last result
    <n>)" in -Status, and -Check and -Start let a new one start. A "running" record keeps the
    2-hour rule."""
    run = up["run"]
    fresh = _iso(-60)
    up["record"]({"state": "started", "from": "0.181.354", "at": fresh})
    r, rec, _ = run(shell, "-Check")
    assert _last(r) == f"upgrade: running since {fresh}", r.stdout + r.stderr
    r, rec, _ = run(shell, "-Status")
    assert r.stdout.strip() == f"upgrade: started {fresh}" and rec == [], r.stdout + r.stderr
    # 6 minutes: no task at all
    at = _iso(-360)
    up["record"]({"state": "started", "from": "0.181.354", "at": at})
    r, rec, _ = run(shell, "-Check")
    assert r.returncode == 0 and _last(r) == "upgrade: may start", r.stdout + r.stderr
    r, rec, _ = run(shell, "-Status")
    assert r.returncode == 0 and r.stdout.strip() == f"upgrade: failed {at}: {NEVER} (no task)", r.stdout + r.stderr
    assert "info" not in " ".join(rec)
    # ours, registered but never run (Ready): its last result
    r, rec, _ = run(shell, "-Status", UP_TASK_STATE="Ready", UP_LAST_RESULT="267011")
    assert r.stdout.strip() == f"upgrade: failed {at}: {NEVER} (last result 267011)", r.stdout + r.stderr
    assert f"info \\{TASK}" in rec
    r, rec, _ = run(shell, "-Status", UP_TASK_STATE="Ready", UP_LAST_RESULT="2147942402")
    assert r.stdout.strip() == f"upgrade: failed {at}: {NEVER} (last result 2147942402)"
    # its result cannot be read: said so
    r, rec, _ = run(shell, "-Status", UP_TASK_STATE="Ready", UP_INFO_FAIL="access denied")
    assert r.stdout.strip() == f"upgrade: failed {at}: {NEVER} (last result unknown)", r.stdout + r.stderr
    # a task another account made is no task of ours
    r, rec, _ = run(shell, "-Status", UP_TASK_STATE="Ready", UP_FOREIGN="user")
    assert r.stdout.strip() == f"upgrade: failed {at}: {NEVER} (no task)"
    r, rec, _ = run(shell, "-Check", UP_TASK_STATE="Running", UP_FOREIGN="user")
    assert _last(r) == "upgrade: may start"
    # ours Running or Queued: it runs (as before)
    for ts in ("Running", "Queued"):
        r, rec, _ = run(shell, "-Check", UP_TASK_STATE=ts)
        assert _last(r) == f"upgrade: running since {at}", (ts, r.stdout + r.stderr)
        r, rec, _ = run(shell, "-Status", UP_TASK_STATE=ts)
        assert r.stdout.strip() == f"upgrade: started {at}", (ts, r.stdout)
    # -Start: a new upgrade (its task removed and registered again)
    r, rec, _ = run(shell, "-Start", UP_TASK_STATE="Ready")
    assert r.returncode == 0 and _last(r) == "upgrade: started", r.stdout + r.stderr
    assert [x for x in rec if x.startswith(("unregister", "register"))] == [
        f"unregister \\{TASK}", f"register \\{TASK}|act|prin|set|False"]
    assert up["read_record"]()["at"] != at
    # a "running" record (its run began) keeps the 2-hour rule
    up["record"]({"state": "running", "from": "0.181.354", "at": at})
    r, rec, _ = run(shell, "-Check")
    assert _last(r) == f"upgrade: running since {at}", r.stdout
    r, rec, _ = run(shell, "-Status")
    assert r.stdout.strip() == f"upgrade: running {at}" and rec == []
    old = _iso(-7300)
    up["record"]({"state": "running", "from": "0.181.354", "at": old})
    r, rec, _ = run(shell, "-Status", UP_TASK_STATE="Ready")
    assert r.stdout.strip() == f"upgrade: failed {old}: stopped part way"


@needs_bash
@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_foundry_slot_reads_a_task_that_never_ran_and_starts_again(w4, tmp_path, shell):
    """foundry-slot with the real PowerShell running the stand-in-fed slot-upgrade.ps1 from the
    slot's bin: status names the task that never ran; upgrade and every reseed are not held."""
    from tests.client.test_slot_upgrade_v355 import _spliced
    root, base = w4["root"], w4["base"]
    (base / "bin" / ".release").write_text("0.181.354\n", encoding="utf-8")
    (base / "bin" / "slot-upgrade.ps1").write_text(_spliced(), encoding="utf-8")
    log = tmp_path / "rec.txt"
    log.write_text("", encoding="utf-8")
    at = _iso(-900)
    (root / "upgrade.json").write_text(json.dumps({"state": "started", "from": "0.181.354", "at": at}), encoding="utf-8")
    env = {"FOUNDRY_POWERSHELL": _posix(shell), "FOUNDRY_SLOT_PROC": _posix(_fake_proc(tmp_path)),
           "UP_LOG": str(log), "UP_ELEVATED": "1", "UP_TASK_STATE": "Ready", "UP_LAST_RESULT": "267011"}
    r = w4["run"]("status", **env)
    lines = r.stdout.splitlines()
    assert lines[lines.index("scripts: v0.181.354") + 1] == f"upgrade: failed {at}: {NEVER} (last result 267011)", \
        r.stdout + r.stderr
    r = w4["run"]("upgrade", **env)
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: started"], r.stdout + r.stderr
    d = json.loads((root / "upgrade.json").read_text(encoding="utf-8"))
    assert d["state"] == "started" and d["at"] != at


# fix round 2: foundry-slot takes slot-upgrade.ps1's first "upgrade: " line, whatever follows

@needs_bash
def test_upgrade_takes_the_first_upgrade_line_not_the_last_line(fs):
    log = fs["log"]
    r = fs["run"]("upgrade", FAKE_CHECK=r"upgrade: may start\nWARNING: a module warning on stderr\n")
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: started"], r.stdout + r.stderr
    assert [x.rsplit(" ", 1)[1] for x in log("ps.log") if x.startswith("-")] == ["-Check", "-Start"]
    r = fs["run"]("upgrade", FAKE_START=r"upgrade: started\r\nsomething after it\n")
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: started"], r.stdout + r.stderr
    log("ps.log")
    r = fs["run"]("upgrade", FAKE_CHECK=r"a line before\nupgrade: running since 2026-12-18T09:00:00Z\nupgrade: may start\n")
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: running since 2026-12-18T09:00:00Z"]
    assert [x.rsplit(" ", 1)[1] for x in log("ps.log") if x.startswith("-")] == ["-Check"]
    r = fs["run"]("upgrade", FAKE_CHECK=r"upgrade: FAIL not the administrator\nmore text\n", FAKE_CHECK_RC="1")
    assert r.returncode == 1 and r.stdout.splitlines() == ["upgrade: FAIL not the administrator"]
    # check of the fixes: -Start's note (a task another account made was removed) comes first;
    # the answer is still its "upgrade: started"
    log("ps.log")
    r = fs["run"]("upgrade", FAKE_START=r"upgrade: note: a task not made by the administrator was removed\nupgrade: started\n")
    assert r.returncode == 0 and r.stdout.splitlines() == ["upgrade: started"], r.stdout + r.stderr
    r = fs["run"]("upgrade", FAKE_START=r"upgrade: note: removed\nupgrade: FAIL could not register the task\n", FAKE_START_RC="1")
    assert r.returncode == 1 and r.stdout.splitlines() == ["upgrade: FAIL could not register the task"]
    # no "upgrade: " line: the last non-empty line is named, as before
    r = fs["run"]("upgrade", FAKE_CHECK=r"first\nsecond\n\n")
    assert r.returncode == 1 and r.stdout.splitlines() == ["upgrade: FAIL slot-upgrade.ps1 -Check answered rc 0: second"]


@needs_bash
def test_a_reseed_reads_the_first_upgrade_line_too(w4, tmp_path):
    env = _reseed_env(w4, tmp_path, FAKE_CHECK=r"upgrade: running since 2026-12-18T09:00:00Z\nWARNING: x\n")
    r = _reseed(env)
    assert r.returncode == 3 and r.stdout.splitlines() == ["busy: upgrade runs"], r.stdout + r.stderr
