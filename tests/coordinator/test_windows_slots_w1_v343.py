"""v0.181.343 (Windows slot parity D49, release W1: the plumbing). A Windows slot runs its
commands in Git for Windows' bash on the host itself (no container): its own layout and
interpreter, the project marker file, a process check and stop by command line (slot-proc), a
mkdir lock where flock is missing, C:/ lane paths and scp-style mirror URLs. Until its Studio
gate is built (W2) a track is never bound to one and a gate never starts on one; v0.181.345
(W2) lifted that, and the tests below that checked the refusal now check the lift
(tests/coordinator/test_windows_gate_w2b_v345.py has the rest).

The shell text runs for real under Git bash where this machine has it. slot-proc is tried only
on a process this test starts and with a random token: never the real gate pattern (this
workstation's own coordinator runs its gates here)."""
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from foundry_coordinator import slotkeep as K
from foundry_coordinator import states as S
from foundry_coordinator import slots as SL
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.test_tracks_manager import env
from tests.stand_in import stand_in

ROOT = Path(__file__).resolve().parents[2]
SLOT_PROC_SRC = ROOT / "contrib" / "studio-slot" / "windows" / "slot-proc"
WIN = {"os": "windows", "studio": "native", "host": "slotadmin@10.0.0.7"}
# v0.181.345: a Windows slot whose installer ran with -StudioUser (it reports studio_gate)
WIN_GATE = {**WIN, "studio_gate": True, "lanes_user": "slotlanes"}  # v0.181.347: and its lanes account (D60)


@pytest.fixture(autouse=True)
def _lanes_checked(monkeypatch):
    """v0.181.351: the upkeep checked the slot's lanes account just now and read a standard
    account (tests/coordinator/test_windows_hardening_v351.py tests the check itself)."""
    from tests.coordinator.test_windows_hardening_v351 import standard_checks
    standard_checks(monkeypatch)


def _gnu_bash():
    for b in ([r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"]
              if os.name == "nt" else []) + [shutil.which("bash") or ""]:
        if b and os.path.exists(b):
            try:
                v = subprocess.run([b, "--version"], capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                continue
            if "GNU bash" in v.stdout:
                return b
    return ""


BASH = _gnu_bash()
needs_bash = pytest.mark.skipif(not BASH, reason="no GNU bash")


def _sh(script, env_=None, timeout=60):
    e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
    return subprocess.run([BASH, "-c", script], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          env={**e, **(env_ or {})})


class _Prof:
    def __init__(self, slots, pid="crash"):
        self.raw, self.id = {"slots": slots}, pid


# ------------------------------------------------------------------ settings and the refusal

def test_a_windows_slot_gets_its_own_layout_and_a_linux_slot_is_unchanged():
    got = SL.configured(_Prof({"w": dict(WIN), "l": {"container": "studio-slot",
                                                     "host": "studio@10.0.0.5"}}))
    w, lin = got["w"], got["l"]
    assert w["repo"] == "C:/Foundry/studio-slot/work/crash"
    assert w["foundry"] == "C:/Foundry/studio-slot/foundry" == w["foundry_host_dir"]
    assert w["python"] == "C:/Foundry/venv/Scripts/python.exe" and w["path_prefix"] == ""
    assert w["official_mcp"] == "C:/Foundry/bin/studio-mcp-official"
    assert w["game_push_url"] == "slotadmin@10.0.0.7:C:/Foundry/studio-slot/crash.git"
    assert (lin["repo"], lin["foundry"], lin["python"]) == ("/home/studio/work/crash",
                                                             "/opt/foundry", "python3")
    # a value the slot's settings name wins (python is derived: not a [slots] setting)
    w2 = SL.configured(_Prof({"w": {**WIN, "foundry": "D:/f", "repo": "D:/g"}}))["w"]
    assert (w2["foundry"], w2["repo"]) == ("D:/f", "D:/g")
    from foundry_automation import schema as SCH
    assert "python" not in {f[0] for f in SCH.SLOT_FIELDS}


def test_a_track_is_bound_to_a_windows_slot_since_w2(tmp_path):
    """v0.181.345 lifted W1's refusal: a track is bound to a Windows slot as to any slot, once
    its installer ran with -StudioUser (studio_gate); without it the refusal names why."""
    c, P, root = env(tmp_path)
    P.profile.raw.setdefault("slots", {}).update({
        "slot-1": {"container": "studio-slot", "host": "studio@10.0.0.5"},
        # v0.181.347 (D60): both with a lanes account (without one the refusal names -LanesUser)
        "slot-w": {**WIN, "lanes_user": "slotlanes"}, "slot-g": dict(WIN_GATE)})
    with pytest.raises(TrackError, match="ran without -StudioUser"):
        c.tracks.create(P, "code", ["T1"], actor="victor", slot="slot-w")
    row = c.tracks.create(P, "code", ["T1"], actor="victor", slot="slot-g")
    assert row["data"]["slot"] == "slot-g" and "studio" in (row["needs"] or [])
    assert SL.studio_refusal({**WIN_GATE, "id": "slot-g"}) == ""
    assert SL.studio_refusal({**WIN, "lanes_user": "slotlanes", "id": "slot-w"}).startswith(
        "slot slot-w is a Windows slot that runs no Studio gate")
    assert SL.studio_refusal({"container": "studio-slot"}) == ""


def test_a_gate_on_a_windows_slot_goes_on_to_the_lock_since_w2(tmp_path, monkeypatch):
    """v0.181.345 lifted W1's refusal: the gate on a Windows slot takes its lock as any slot's,
    and a refusal (studio_refusal, empty today) still stops it before any lock."""
    from foundry_coordinator import studio_calls as SC
    c, P, root = env(tmp_path)
    c.approve("game", "B1", [], "victor")
    t = c.store.task("game", "B1")
    acquired, stopped = [], []
    monkeypatch.setattr(c, "_held", lambda *a, **k: False, raising=False)
    monkeypatch.setattr(c, "_acquire", lambda *a, **k: acquired.append(a) or None, raising=False)
    calls = SC.StudioCalls(c) if not getattr(c, "studio_calls", None) else c.studio_calls
    monkeypatch.setattr(calls, "_slot", lambda P_: {**WIN_GATE, "id": "slot-w"})
    monkeypatch.setattr(calls, "_tooling", lambda P_, t_, o, run, why: stopped.append(why))
    d = calls._d(P, "B1")
    d["pending"] = {"req": {}}
    calls._save(P, "B1", d)
    monkeypatch.setattr(c, "_acquire", lambda *a, **k: acquired.append(a) or "held", raising=False)
    assert calls._start(P, t, {"req": {}}) is False and len(acquired) == 1   # the lock is asked
    assert stopped == []
    # a refusal, were there one, stops the gate before any lock, with a run id of its own
    acquired.clear()
    monkeypatch.setattr(SL, "studio_refusal", lambda s: "a test refusal")
    d = calls._d(P, "B1")
    d["pending"] = {"req": {}}
    calls._save(P, "B1", d)
    assert calls._start(P, t, {"req": {}}) is False
    assert acquired == [] and stopped == ["the scripted Studio gate could not start: a test "
                                          "refusal"]
    assert calls._start(P, t, {"req": {}, "track": "art"}) is False
    last = calls._d(P, "B1")["last"]
    assert last["result"] == "ERROR" and last["run_id"].startswith("B1-refused-")


# ------------------------------------------------------------------ the gate's command line

def test_the_pipeline_wrapper_names_the_os_and_python_only_for_windows():
    lin = SL.wrap_pipeline({**SL.DEFAULTS, "container": "studio-slot", "id": "s1",
                            "repo": "/home/studio/work/AnimalUprising", "host": "studio@h"},
                           ["pipeline"], "/w", "T1", "abc")
    # exactly the argv a Linux slot got before this release
    assert lin == [sys.executable, "-m", "foundry_coordinator.slots", "run",
                   "--container", "studio-slot", "--slot-repo", "/home/studio/work/AnimalUprising",
                   "--foundry", "/opt/foundry", "--path-prefix", SL.DEFAULTS["path_prefix"],
                   "--worktree", "/w", "--task", "T1", "--head", "abc", "--checkout-timeout", "600",
                   "--host", "studio@h", "--ssh", lin[lin.index("--ssh") + 1],
                   "--au-push-url", SL.game_push_url({"host": "studio@h", "container": "c"}),
                   "--foundry-push-url", "", "--foundry-host-dir", "", "--", "pipeline"]
    s = SL.configured(_Prof({"w": dict(WIN)}))["w"]
    win = SL.wrap_pipeline({**s, "id": "w"}, ["pipeline"], "/w", "T1", "abc")
    i = win.index("--os")
    assert win[i:i + 4] == ["--os", "windows", "--python", "C:/Foundry/venv/Scripts/python.exe"]
    assert win.index("--") > i


def test_slots_run_carries_the_os_and_python_into_the_gate(monkeypatch):
    seen = {}

    class Mark:
        def __init__(self, *a):
            pass

        def start(self):
            return self

        def stop(self):
            pass
    monkeypatch.setattr(SL, "GateMark", Mark)
    monkeypatch.setattr(SL, "_run_gate", lambda a, slot: seen.update(slot) or 0)
    base = ["run", "--container", "", "--slot-repo", "C:/Foundry/studio-slot/work/crash",
            "--worktree", "/w", "--task", "T1", "--head", "abc"]
    assert SL.main(base + ["--os", "windows", "--python", "C:/py/python.exe", "--", "x"]) == 0
    assert seen["os"] == "windows" and seen["python"] == "C:/py/python.exe"
    seen.clear()
    assert SL.main(base + ["--", "x"]) == 0
    assert "os" not in seen and "python" not in seen          # a Linux slot as before


# ------------------------------------------------------------------ the guard reads slot.env

@needs_bash
def test_the_guard_reads_a_windows_slots_marker_file(tmp_path, monkeypatch):
    f = tmp_path / "slot.env"
    monkeypatch.setattr(SL, "WINDOWS_SLOT_ENV", f.as_posix())
    slot = dict(WIN)
    f.write_bytes(b"FOUNDRY_SLOT=slot-w\r\nSLOT_PROJECT=crash\r\n")        # CRLF read too
    assert _sh(SL.guard_sh("crash", slot) + "echo PASSED").stdout.strip() == "PASSED"
    r = _sh(SL.guard_sh("other", slot) + "echo PASSED")
    assert r.returncode == 9 and "SLOT-GUARD this slot serves crash, not other" in r.stdout
    # the environment wins over the file; no file and no environment = animaluprising
    r = _sh(SL.guard_sh("other", slot) + "echo PASSED", {"SLOT_PROJECT": "other"})
    assert r.stdout.strip() == "PASSED"
    f.unlink()
    assert _sh(SL.guard_sh("crash", slot) + "echo PASSED").returncode == 9
    # a Linux slot's guard is the one it was
    assert "slot.env" not in SL.guard_sh("crash", {"container": "studio-slot"})
    assert SL.guard_sh("crash") == SL.guard_sh("crash", {"container": "studio-slot"})


# ------------------------------------------------------------------ the mkdir lock

@needs_bash
def test_the_mkdir_lock_waits_times_out_takes_over_a_dead_one_and_cleans_up(tmp_path):
    root = tmp_path.as_posix()
    slot = {**WIN, "foundry_host_dir": root + "/foundry"}
    d = tmp_path / ".slot.lock.d"
    held = subprocess.Popen([BASH, "-c", SL.host_lock(slot, 5) + "echo HELD; sleep 6"],
                            stdout=subprocess.PIPE, text=True)
    assert held.stdout.readline().strip() == "HELD" and d.is_dir()
    r = _sh(SL.host_lock(slot, 1, "echo 'TIMED OUT'; exit 75") + "echo GOT")
    assert r.returncode == 75 and "TIMED OUT" in r.stdout          # a held lock: on_timeout
    held.wait(timeout=30)
    assert not d.exists()                                           # gone when its shell ended
    assert _sh(SL.host_lock(slot, 2) + "echo GOT").stdout.strip() == "GOT"
    assert not d.exists()
    d.mkdir()                                                       # a holder that died long ago
    (d / "owner").write_text("123.4.5")
    old = time.time() - SL.LOCK_STALE_S - 60
    os.utime(d, (old, old))
    r = _sh(SL.host_lock(slot, 3, "echo 'TIMED OUT'") + "echo GOT")
    assert r.stdout.strip() == "GOT" and not d.exists()
    assert not list(tmp_path.glob(".slot.lock.d.stale.*"))
    # a holder whose lock was taken over never removes the new holder's lock
    held = subprocess.Popen([BASH, "-c", SL.host_lock(slot, 5) + "echo HELD; sleep 4"],
                            stdout=subprocess.PIPE, text=True)
    assert held.stdout.readline().strip() == "HELD"
    (d / "owner").write_text("another-holder")                      # as after a takeover
    held.wait(timeout=30)
    assert d.is_dir() and (d / "owner").read_text() == "another-holder"
    shutil.rmtree(d)
    # Linux keeps flock
    assert "flock" in SL.host_lock({"container": "c", "foundry_host_dir": "/srv/s/foundry"})


# ------------------------------------------------------------------ the busy check and stop

def _fake_proc(tmp_path, rc, text=""):
    p = tmp_path / "bin" / "slot-proc"
    p.parent.mkdir(exist_ok=True)
    stand_in(p, f"#!/bin/bash\necho \"$1 $2\" >> {(tmp_path / 'proc.log').as_posix()}\n"
                  f"echo '{text}'\nexit {rc}\n")
    return p.as_posix()


@needs_bash
def test_the_busy_guard_asks_slot_proc_and_counts_an_unknown_answer_as_busy(tmp_path,
                                                                           monkeypatch):
    slot = {**WIN, "foundry_host_dir": tmp_path.as_posix() + "/foundry"}
    monkeypatch.setattr(SL, "SLOT_PROC", _fake_proc(tmp_path, 10))
    r = _sh(SL.busy_guard(slot) + "echo IDLE")
    assert r.stdout.strip() == "IDLE"
    # v0.181.346: a lane's relay connector too (it runs with no wrapper in its command line)
    assert (tmp_path / "proc.log").read_text().split(" ", 1) == ["busy",
                                                                SL.WINDOWS_BUSY_PATTERN + "\n"]
    monkeypatch.setattr(SL, "SLOT_PROC", _fake_proc(tmp_path, 0, "123 python -m x"))
    r = _sh(SL.busy_guard(slot) + "echo IDLE")
    assert r.returncode == SL.BUSY_RC and "runs on the slot: 123 python -m x" in r.stdout
    # 1 is not idle (an uncaught PowerShell error exits 1): it counts as busy
    monkeypatch.setattr(SL, "SLOT_PROC", _fake_proc(tmp_path, 1))
    assert _sh(SL.busy_guard(slot) + "echo IDLE").returncode == SL.BUSY_RC
    monkeypatch.setattr(SL, "SLOT_PROC", _fake_proc(tmp_path, 4))
    r = _sh(SL.busy_guard(slot) + "echo IDLE")
    assert r.returncode == SL.BUSY_RC and "cannot check the processes on the slot (slot-proc rc 4)" \
        in r.stdout
    monkeypatch.setattr(SL, "SLOT_PROC", (tmp_path / "none").as_posix())   # not installed
    assert _sh(SL.busy_guard(slot) + "echo IDLE").returncode == SL.BUSY_RC
    # a live gate marker still counts first
    (tmp_path / f"slot-busy.gate.T1-1-1").write_text(f"until={int(time.time()) + 600}\n")
    monkeypatch.setattr(SL, "SLOT_PROC", _fake_proc(tmp_path, 10))
    r = _sh(SL.busy_guard(slot) + "echo IDLE")
    assert r.returncode == SL.BUSY_RC and "slot-busy.gate.T1-1-1" in r.stdout


def test_stop_on_a_windows_slot_uses_slot_proc_under_the_guard(monkeypatch):
    got = []
    monkeypatch.setattr(SL, "_docker", lambda slot, script, timeout=None, stdout=None:
                        got.append(script))
    SL.stop({**WIN, "id": "slot-w"}, "crash")
    s = got[0]
    assert s.startswith("if [ -z ") and "SLOT-GUARD" in s                 # the guard first
    assert "C:/Foundry/bin/slot-proc kill " in s and "pkill" not in s
    assert "studio_calls|projects[.](animaluprising|roblox)[.]studio_gate" in s
    got.clear()
    SL.stop({"container": "studio-slot"}, "crash")
    assert "pkill -f 'foundry_coordinator.studio_calls'" in got[0]       # Linux as it was


@pytest.mark.skipif(os.name != "nt" or not BASH, reason="Windows with Git bash only")
def test_slot_proc_finds_and_stops_only_the_process_it_is_asked_about(tmp_path):
    tok = "slotproctest" + uuid.uuid4().hex                 # never the real gate pattern
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", tok])
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)",
                              "slotproctest" + uuid.uuid4().hex])
    try:
        time.sleep(1.5)
        run = lambda *a: subprocess.run([BASH, SLOT_PROC_SRC.as_posix(), *a],  # noqa: E731
                                        capture_output=True, text=True, timeout=120)
        r = run("busy", tok)
        assert r.returncode == 0 and tok in r.stdout and str(p.pid) in r.stdout
        assert run("busy", "nomatch" + uuid.uuid4().hex).returncode == 10
        r = run("kill", tok)
        # a venv's python.exe is a launcher with the base python as its child: both match,
        # and the child may go with its parent (taskkill /T) before its own turn
        assert r.returncode == 0 and r.stdout.strip() in ("killed 1", "killed 2")
        p.wait(timeout=30)
        assert run("busy", tok).returncode == 10
        assert other.poll() is None                         # the other one runs on
        assert run("frobnicate", tok).returncode == 2
    finally:
        for x in (p, other):
            if x.poll() is None:
                x.kill()


# ------------------------------------------------------------------ paths and the lease

def test_a_windows_lane_path_is_copied_to_and_a_linux_relative_one_is_not(monkeypatch):
    got = []

    class R:
        stdout = b"2\n"
    monkeypatch.setattr(SL, "_docker", lambda slot, script, timeout=None: got.append(script) or R())
    assert SL.copy_to_lane({**WIN}, "C:/Foundry/studio-slot/work/crash",
                           "C:/Foundry/lanes/crash/l1", "T1") == 2
    assert "C:/Foundry/lanes/crash/l1" in got[0]
    assert SL.copy_to_lane({"container": "c"}, "/w", "C:/Foundry/lanes/crash/l1", "T1") == 0
    assert len(got) == 1


def test_the_bare_copy_path_reads_a_windows_slots_scp_url():
    s = SL.configured(_Prof({"w": dict(WIN)}))["w"]
    assert K.bare_path(s) == "C:/Foundry/studio-slot/crash.git"
    assert K.bare_path({"game_push_url": "ssh://studio@h/srv/studio-slot/AU.git"}) == \
        "/srv/studio-slot/AU.git"
    assert K.bare_path({"game_push_url": "h:C:/x.git"}) == ""     # a Linux slot: never scp


def test_the_lease_is_written_on_a_windows_slot(monkeypatch):
    got = []
    monkeypatch.setattr(K, "_run", lambda argv, timeout=None, stdout=None:
                        got.append(argv) or (0, ""))
    s = SL.configured(_Prof({"w": dict(WIN)}))["w"]
    assert K.lease(s, True, "a track", owner="ws-crash") is True
    assert "C:/Foundry/studio-slot/slot-busy.lease.ws-crash" in got[0][-1]


# ------------------------------------------------------------------ the installer

def test_the_windows_installer_writes_the_marker_and_installs_slot_proc():
    s = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    assert '"FOUNDRY_SLOT=$slot`nSLOT_PROJECT=$project`nFOUNDRY_PROJECT=$project`nSLOT_GAME=$game`n"' in s
    assert 'Join-Path $slotDir "slot.env"' in s
    assert 'contrib\\studio-slot\\windows\\slot-proc") (Join-Path $bin "slot-proc")' in s
    # v0.181.351 (A-L4): checked right after the enrolment, starting with a letter or digit
    assert "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$" in s
    assert SL.WINDOWS_SLOT_ENV == "C:/Foundry/studio-slot/slot.env"
    assert SL.SLOT_PROC == "C:/Foundry/bin/slot-proc"
    assert SLOT_PROC_SRC.read_bytes().startswith(b"#!/bin/bash\n")
    assert b"\r\n" not in SLOT_PROC_SRC.read_bytes()


# ------------------------------------------------------------------ lanes and the slot fill

from tests.coordinator.test_lane_track import world  # noqa: E402,F401  (the lane fixture)


def _windows_lane_slot(world):
    s = world["P"].profile.raw["slots"]["slot-4"]
    s.update(os="windows", studio="native", container="", host="", studio_gate=True)
    return s


def test_a_remote_lane_on_a_windows_slot_is_still_made(world):
    c, P = world["c"], world["P"]
    _windows_lane_slot(world)
    row = c.tracks.create(P, "remote1", ["T1"], actor="victor", slot="slot-4")
    assert row["data"]["host"] == "slot-4" and "studio" not in (row["needs"] or [])
    assert os.path.isdir(row["data"]["remote_worktree"])


def test_the_slot_fill_offers_a_windows_slot_for_lanes_and_bound_tracks_since_w2(world):
    from foundry_coordinator import slotfill
    c, P = world["c"], world["P"]
    _windows_lane_slot(world)
    P.profile.raw["slots"]["slot-1"] = {"container": "studio-slot", "host": "studio@10.0.0.5"}
    assert slotfill.free_slots(c, P) == ["slot-1", "slot-4"]          # remote lanes on
    from foundry_coordinator import automation
    automation.set_live(P, "remote_lanes", False)
    # v0.181.345 (D49 W2): a bound track runs its Studio gate on a Windows slot too
    assert slotfill.free_slots(c, P) == ["slot-1", "slot-4"]


def test_the_slot_fill_gives_a_windows_slot_any_sprint_but_blender_since_w2(world, monkeypatch):
    from foundry_coordinator import slotfill
    c, P = world["c"], world["P"]
    _windows_lane_slot(world)
    P.profile.raw["slots"]["slot-z"] = {"container": "studio-slot", "host": "studio@10.0.0.5"}
    # the needs come from the track analysis, as `tracks create` reads them
    plain, studio = {"needs": ["backend"]}, {"needs": ["studio"]}
    assert slotfill._slot_for(c, P, ["slot-4", "slot-z"], "T1", plain) == "slot-4"
    # v0.181.345 (D49 W2): Studio runs on a Windows slot; Blender does not (outside D49)
    assert slotfill._slot_for(c, P, ["slot-4", "slot-z"], "B1", studio) == "slot-4"
    assert slotfill._slot_for(c, P, ["slot-4"], "B1", {"needs": ["blender"]}) == ""
    assert slotfill._slot_for(c, P, ["slot-4", "slot-z"], "B1",
                              {"needs": ["studio", "blender"]}) == "slot-z"
    assert slotfill._slot_for(c, P, ["slot-4"], "T1", None) == ""    # unknown: may need Blender
    assert slotfill._slot_for(c, P, ["slot-z"], "B1", None) == "slot-z"        # Linux as before
    # pick() passes over a sprint no free slot takes, saying why, and names the slot
    an = {"sprints": {"T1": {"needs": ["studio"], "files": ["src/a.txt"]},
                      "B1": {"needs": ["backend"], "files": ["art/b.txt"]}}}
    monkeypatch.setattr(c.tracks, "analyze", lambda P_: an)
    monkeypatch.setattr(slotfill, "_clash", lambda an_, tid, others: "")
    monkeypatch.setattr(c.tracks, "main_tasks", lambda P_: [{"task_id": "X", "state": S.IMPLEMENTING}])
    c.approve("game", "T1", [], "victor")
    c.approve("game", "B1", [], "victor")
    an["sprints"]["T1"]["needs"] = ["blender"]
    got = slotfill.pick(c, P, ["slot-4"])
    assert got.get("sprint") == "B1" and got["slot"] == "slot-4", got
    an["sprints"]["B1"]["needs"] = ["blender"]
    got = slotfill.pick(c, P, ["slot-4"])
    assert "sprint" not in got and "T1 needs Blender; only Windows slots are free (they run " \
        "no Blender pipeline)" in got["why"]
    assert slotfill.pick(c, P, ["slot-z"])["slot"] == "slot-z"


def test_a_lane_already_on_a_windows_slot_is_given_back_by_set_slot(world):
    c, P = world["c"], world["P"]
    _windows_lane_slot(world)
    row = c.tracks.create(P, "remote1", ["T1"], actor="victor", slot="slot-4")
    assert c.tracks.set_slot(P, "remote1", "slot-4")["name"] == row["name"]   # a no-op
