"""A gate runner stopped on Linux never takes the coordinator with it (v0.181.364).

Before: fast_lane's and studio_calls' _spawn started the runner in the coordinator's own process
group on Linux (Windows got CREATE_NEW_PROCESS_GROUP), and _kill_tree sent SIGTERM to the runner's
whole group. So a Studio gate that ran out of time, or was cancelled, stopped the coordinator too.
autoheal's place-check did the same. Now each runner gets its own session, and the kill
(foundry_platform.term_tree) never signals the caller's own group."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import foundry_platform as plat
from foundry_coordinator import autoheal, fast_lane, studio_calls

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")


def _posix(monkeypatch, *, ours: int, groups: dict):
    """term_tree's POSIX branch with a made-up process table: our group, and pid -> group."""
    seen = []
    monkeypatch.setattr(plat, "is_windows", lambda: False)
    monkeypatch.setattr(os, "getpgrp", lambda: ours, raising=False)
    monkeypatch.setattr(os, "getpgid", lambda pid: groups[pid], raising=False)
    monkeypatch.setattr(os, "killpg", lambda g, s: seen.append(("killpg", g)), raising=False)
    monkeypatch.setattr(os, "kill", lambda p, s: seen.append(("kill", p)))
    monkeypatch.setattr(signal, "SIGTERM", 15, raising=False)
    return seen


@pytest.mark.parametrize("kill", [fast_lane.FastLane._kill_tree, studio_calls._kill_tree, plat.term_tree])
def test_a_runner_that_leads_its_own_group_is_ended_with_its_group(monkeypatch, kill):
    seen = _posix(monkeypatch, ours=100, groups={4242: 4242})
    kill(4242)
    assert seen == [("killpg", 4242)]


@pytest.mark.parametrize("kill", [fast_lane.FastLane._kill_tree, studio_calls._kill_tree, plat.term_tree])
def test_a_runner_in_our_own_group_is_ended_alone(monkeypatch, kill):
    """A runner an older coordinator started (no session of its own) shares our group: only the
    runner gets the signal, never the group."""
    seen = _posix(monkeypatch, ours=100, groups={4242: 100})
    kill(4242)
    assert seen == [("kill", 4242)]


def test_our_own_group_is_never_signalled_even_when_the_pid_leads_it(monkeypatch):
    seen = _posix(monkeypatch, ours=100, groups={100: 100})
    plat.term_tree(100)
    assert ("killpg", 100) not in seen


def test_a_process_that_is_gone_is_tried_alone(monkeypatch):
    seen = _posix(monkeypatch, ours=100, groups={})
    monkeypatch.setattr(os, "getpgid", lambda pid: (_ for _ in ()).throw(ProcessLookupError()), raising=False)
    plat.term_tree(4242)
    assert seen == [("kill", 4242)]


def test_windows_still_ends_the_tree_with_taskkill(monkeypatch):
    seen = []
    monkeypatch.setattr(plat, "is_windows", lambda: True)
    monkeypatch.setattr(plat.subprocess, "run", lambda argv, **kw: seen.append(argv))
    fast_lane.FastLane._kill_tree(4242)
    studio_calls._kill_tree(4243)
    assert seen == [["taskkill", "/T", "/F", "/PID", "4242"], ["taskkill", "/T", "/F", "/PID", "4243"]]


def _popen_kw(monkeypatch, windows: bool):
    got = []
    monkeypatch.setattr(plat, "is_windows", lambda: windows)

    def popen(cmd, **kw):
        got.append(kw)
        return SimpleNamespace(pid=1)
    monkeypatch.setattr(subprocess, "Popen", popen)
    return got


@pytest.mark.parametrize("windows", [False, True])
def test_both_spawns_give_the_runner_its_own_group(tmp_path, monkeypatch, windows):
    got = _popen_kw(monkeypatch, windows)
    fast_lane.FastLane._spawn(None, ["x"], str(tmp_path / "a.log"), "r1")
    studio_calls.StudioCalls._spawn(None, ["x"], str(tmp_path / "b.log"), "r2")
    for kw in got:
        if windows:                    # the flag's value exists only on a Windows host
            assert "creationflags" in kw and "start_new_session" not in kw
            assert kw["creationflags"] & getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) \
                == getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            assert kw.get("start_new_session") is True and not kw.get("creationflags")


@pytest.mark.parametrize("windows", [False, True])
def test_the_place_check_gets_its_own_group_too(tmp_path, monkeypatch, windows):
    """autoheal starts place-check (through the coordinator's own step) and ends it with
    studio_calls._kill_tree."""
    from tests.coordinator.test_lead_coverage_v336 import MISSING, _c, _stop
    c, P, clock = _c(tmp_path, monkeypatch)
    monkeypatch.setattr(autoheal, "_can_check", lambda c, P: True)
    monkeypatch.setattr(fast_lane, "settings", lambda P: {"gate_module": "gm.studio_gate"})
    monkeypatch.setattr(studio_calls, "game_flags", lambda P: [])
    started = []

    def popen(argv, **kw):
        started.append((argv, kw))
        return SimpleNamespace(pid=4242)
    monkeypatch.setattr(autoheal.subprocess, "Popen", popen)
    monkeypatch.setattr(autoheal, "pid_alive", lambda pid: False)
    monkeypatch.setattr(plat, "is_windows", lambda: windows)
    _stop(c, P, "scripted Studio gate: " + MISSING)
    clock[0] += autoheal.OWNER_RECHECK_S
    assert autoheal.step(c, P, c.store.task("crash", "GP-1")) is True
    [(argv, kw)] = started
    assert argv[-1] == "place-check"
    if windows:
        assert kw.get("creationflags") == plat.CREATE_NO_WINDOW and "start_new_session" not in kw
    else:
        assert kw.get("start_new_session") is True and "creationflags" not in kw


@pytest.mark.parametrize("pipeline,killed", [
    ({"pid": 5151, "phase": "calls"}, [5151]),
    ({"pid": 7272, "ppid": 5151, "phase": "bots"}, [5151]),   # Windows: 5151 is the venv launcher
    ({"pid": 5151, "phase": "done"}, []),            # it finished: the pid may be anyone's now
    ({"pid": 6161, "phase": "calls"}, []),           # another pipeline wrote the file
    (None, [])])                                     # no file: nothing says it is ours
def test_after_a_restart_only_our_own_pipeline_is_stopped_by_its_pid(tmp_path, monkeypatch,
                                                                    pipeline, killed):
    import json
    gd = tmp_path / "gate"
    gd.mkdir()
    if pipeline is not None:
        (gd / studio_calls.PIPELINE_FILE).write_text(json.dumps(pipeline), encoding="utf-8")
    events, got = [], []
    me = SimpleNamespace(_procs={}, _gate_dir=lambda P, tid: str(gd), _slot=lambda P: None,
                         _stop_playtest=lambda P, tid: None,
                         _release_runner_lock=lambda tid, P: None,
                         store=SimpleNamespace(event=lambda *a, **k: events.append(a)))
    monkeypatch.setattr(studio_calls, "pid_alive", lambda pid: True)
    monkeypatch.setattr(studio_calls, "_kill_tree", got.append)
    studio_calls.StudioCalls._kill(me, SimpleNamespace(id="game"), "T1", {"pid": 5151}, "cancel")
    assert got == killed and any(e[2] == "studio_calls_stopped" for e in events)


def test_the_pipeline_file_names_the_pid_the_coordinator_recorded(tmp_path):
    """Through a real spawn and a real pipeline (here a bad runner: the record is written first).
    On Windows the recorded pid is the venv launcher's, so the file names it as ppid there."""
    import json
    repo = tmp_path / "repo"
    repo.mkdir()
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    p = subprocess.Popen([sys.executable, "-m", "foundry_coordinator.studio_calls", "pipeline",
                          "--repo", str(repo), "--sprint", "T1", "--run-id", "r1",
                          "--runner", "no_such_runner_module", "--host-timeout-min", "0.2"],
                         env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pj = repo / ".plan" / "tmp" / "gate" / "T1" / studio_calls.PIPELINE_FILE
    try:
        end = time.monotonic() + 60
        while not pj.exists():
            assert time.monotonic() < end, "no pipeline record"
            time.sleep(0.05)
        rec = json.loads(pj.read_text(encoding="utf-8"))
        assert p.pid in (rec["pid"], rec["ppid"])
    finally:
        if p.poll() is None:
            try:
                studio_calls._kill_tree(p.pid)       # the launcher's tree on Windows
            except OSError:
                pass
        p.wait(timeout=20)


# -- a stopped Studio-calls pipeline ends the step it waits on ------------------------------------

def test_the_pipeline_ends_its_step_when_it_is_stopped_on_posix(monkeypatch):
    """Each step runs in a session of its own; the pipeline's SIGTERM handler ends it."""
    got = {}
    monkeypatch.setattr(plat, "is_windows", lambda: False)
    monkeypatch.setattr(signal, "signal", lambda sig, fn: got.setdefault("fn", fn))
    assert studio_calls.main(["pipeline", "--repo", ".", "--sprint", "bad id", "--run-id", "r"]) == 2
    assert got["fn"] is studio_calls._end_with_step
    killed = []
    monkeypatch.setattr(studio_calls, "_kill_tree", killed.append)
    monkeypatch.setitem(studio_calls._STEP, "pid", 4343)
    with pytest.raises(SystemExit) as e:
        studio_calls._end_with_step(15, None)
    assert e.value.code == 143 and killed == [4343]
    monkeypatch.setattr(plat, "is_windows", lambda: True)          # taskkill /T reaches it there
    got.clear()
    studio_calls.main(["pipeline", "--repo", ".", "--sprint", "bad id", "--run-id", "r"])
    assert not got


# -- the real thing (Linux) -----------------------------------------------------------------------

CHILD = ("import subprocess, sys, time\n"
         "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
         "print('grandchild', c.pid, flush=True)\n"
         "time.sleep(60)\n")


def _grandchild(log) -> int:
    """The pid the runner printed (the log's first lines are the command itself)."""
    end = time.monotonic() + 20
    while time.monotonic() < end:
        for line in log.read_text(encoding="utf-8").splitlines():
            if line.startswith("grandchild "):
                return int(line.split()[1])
        time.sleep(0.05)
    raise AssertionError("the runner printed no pid")


def _gone(pid: int, within: float = 10.0) -> bool:
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:                                     # a zombie child of ours counts as gone
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return True
        except ChildProcessError:
            pass
        time.sleep(0.05)
    return False


@posix_only
@pytest.mark.parametrize("spawn,kill", [
    (fast_lane.FastLane._spawn, fast_lane.FastLane._kill_tree),
    (studio_calls.StudioCalls._spawn, studio_calls._kill_tree)])
def test_a_stopped_runner_and_its_children_end_and_we_do_not(tmp_path, spawn, kill):
    log = tmp_path / "gate.log"
    proc = spawn(None, [sys.executable, "-c", CHILD], str(log), "r1")
    try:
        grandchild = _grandchild(log)
        assert os.getpgid(proc.pid) == proc.pid != os.getpgrp()
        kill(proc.pid)                           # before the fix this SIGTERMed this test run too
        proc.wait(timeout=10)
        assert _gone(grandchild)
    finally:
        if proc.poll() is None:
            proc.kill()


STEP = ("import os, signal, sys\n"
        "from foundry_coordinator import studio_calls as SC\n"
        "signal.signal(signal.SIGTERM, SC._end_with_step)\n"
        "SC.run_step([sys.executable, '-c', 'import os, time; open(sys.argv[1], \"w\").write(str(os.getpid())); "
        "time.sleep(60)'.replace('sys.argv[1]', repr(sys.argv[1]))], '.', 120)\n")


@posix_only
def test_a_stopped_pipeline_takes_its_running_step_with_it(tmp_path):
    """Before: the step (its own session) kept driving Studio after the gate was cancelled."""
    pidfile = tmp_path / "step.pid"
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    proc = subprocess.Popen([sys.executable, "-c", STEP, str(pidfile)], env=env, start_new_session=True)
    try:
        step, end = 0, time.monotonic() + 20
        while not step:
            assert time.monotonic() < end, "the step never started"
            try:
                step = int(pidfile.read_text(encoding="utf-8") or 0)
            except (OSError, ValueError):
                time.sleep(0.05)
        assert os.getpgid(step) == step != os.getpgid(proc.pid)
        studio_calls._kill_tree(proc.pid)                # what the coordinator's _kill does
        assert proc.wait(timeout=10) == 143
        assert _gone(step)
    finally:
        if proc.poll() is None:
            proc.kill()


@posix_only
def test_a_runner_left_in_our_group_is_stopped_alone(tmp_path):
    """After a coordinator restart the runner an older coordinator started is in its group."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert os.getpgid(proc.pid) == os.getpgrp()
        studio_calls._kill_tree(proc.pid)
        assert proc.wait(timeout=10) == -signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()
