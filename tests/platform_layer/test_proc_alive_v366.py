"""tests/proc_alive.alive, the one helper for tests that end processes (v0.181.366).

The "Platform (ubuntu-24.04)" flake of 2026-12-21: the kill_tree test's loop saw the child as a
zombie (ended), and the last look counted it as running, because init reaped it between
kill(0) and the read of /proc/<pid>/stat, and a read that failed counted as running."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import time

import pytest

from tests import proc_alive as PA


def _fake(monkeypatch, kills, stat):
    seq = iter(kills)

    def kill(pid, sig):
        assert sig == 0
        r = next(seq)
        if r is not None:
            raise r
    monkeypatch.setattr(PA.os, "kill", kill)

    def fake_open(path, mode="r", *a, **kw):
        assert str(path) == "/proc/4242/stat" and mode == "rb"
        if isinstance(stat, BaseException):
            raise stat
        return io.BytesIO(stat)
    monkeypatch.setattr(PA, "open", fake_open, raising=False)
    return seq


def test_reaped_between_the_two_looks_counts_as_ended(monkeypatch):
    seq = _fake(monkeypatch, [None, ProcessLookupError()], FileNotFoundError())
    assert PA.alive(4242, windows=False) is False
    assert next(seq, "done") == "done"                   # kill(0) was asked twice


def test_a_zombie_counts_as_ended(monkeypatch):
    _fake(monkeypatch, [None], b"4242 (python3) Z 1 4242 4242")
    assert PA.alive(4242, windows=False) is False
    _fake(monkeypatch, [None], b"4242 (python3) X 1 4242 4242")
    assert PA.alive(4242, windows=False) is False


def test_a_running_process_whose_name_has_spaces_and_brackets(monkeypatch):
    _fake(monkeypatch, [None], b"4242 (a (b) Z c) S 1 4242 4242")
    assert PA.alive(4242, windows=False) is True


def test_no_proc_and_still_answering_counts_as_running(monkeypatch):
    _fake(monkeypatch, [None, None], FileNotFoundError())
    assert PA.alive(4242, windows=False) is True


def test_gone_at_the_first_look_and_another_users_process(monkeypatch):
    _fake(monkeypatch, [ProcessLookupError()], b"")
    assert PA.alive(4242, windows=False) is False
    _fake(monkeypatch, [PermissionError()], b"4242 (x) S 1")
    assert PA.alive(4242, windows=False) is True


def test_windows_matches_the_whole_pid(monkeypatch):
    out = {"text": ""}
    monkeypatch.setattr(PA.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, out["text"], ""))
    out["text"] = "python.exe                 26420 Console    1     10,000 K\n"
    assert PA.alive(2642, windows=True) is False
    out["text"] = "python.exe                  2642 Console    1     10,000 K\n"
    assert PA.alive(2642, windows=True) is True
    out["text"] = "INFO: No tasks are running which match the specified criteria.\n"
    assert PA.alive(2642, windows=True) is False


def test_a_real_process_before_and_after_it_ends():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert PA.alive(p.pid) is True
        p.kill()
        p.wait(timeout=30)
        t0 = time.time()
        while PA.alive(p.pid) and time.time() - t0 < 15:
            time.sleep(0.2)
        assert PA.alive(p.pid) is False
    finally:
        if p.poll() is None:
            p.kill()


@pytest.mark.skipif(os.name == "nt", reason="zombies are POSIX")
def test_a_real_zombie_counts_as_ended():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    state, t0 = b"", time.time()
    while state != b"Z" and time.time() - t0 < 15:      # ended, not reaped: a zombie
        try:
            with open(f"/proc/{p.pid}/stat", "rb") as f:
                stat = f.read()
            state = stat[stat.rindex(b")") + 2:][:1]
        except OSError:
            break                                        # reaped by someone else: not a zombie test
        time.sleep(0.05)
    if state != b"Z":
        p.wait(timeout=30)
        pytest.skip("the child never showed as a zombie here")
    assert PA.alive(p.pid) is False
    p.wait(timeout=30)
    assert PA.alive(p.pid) is False
