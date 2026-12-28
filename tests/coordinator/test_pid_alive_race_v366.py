"""supervisor.pid_alive: a process reaped between kill(0) and the /proc read is dead
(v0.181.366; the same race as the Platform flake of 2026-12-21)."""
from __future__ import annotations

import os

from foundry_coordinator import supervisor as SV


def _posix(monkeypatch, kills, read_error=FileNotFoundError()):
    seq = iter(kills)

    def kill(pid, sig):
        assert sig == 0
        r = next(seq)
        if r is not None:
            raise r
    monkeypatch.setattr(SV._plat, "is_windows", lambda: False)
    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "WNOHANG", 1, raising=False)

    def waitpid(pid, flags):
        raise ChildProcessError()                        # not our child
    monkeypatch.setattr(os, "waitpid", waitpid, raising=False)

    def fake_open(path, *a, **kw):
        assert str(path) == "/proc/4242/stat"
        raise read_error
    monkeypatch.setattr(SV, "open", fake_open, raising=False)
    return seq


def test_reaped_between_kill_and_the_read_is_dead(monkeypatch):
    seq = _posix(monkeypatch, [None, ProcessLookupError()])
    assert SV.pid_alive(4242) is False
    assert next(seq, "done") == "done"


def test_a_read_that_fails_while_it_still_answers_is_alive(monkeypatch):
    _posix(monkeypatch, [None, None])
    assert SV.pid_alive(4242) is True
    _posix(monkeypatch, [None, PermissionError()], read_error=PermissionError())
    assert SV.pid_alive(4242) is True


def test_a_stat_without_a_name_asks_again(monkeypatch):
    seq = iter([None, ProcessLookupError()])
    monkeypatch.setattr(SV._plat, "is_windows", lambda: False)
    monkeypatch.setattr(os, "kill", lambda pid, sig: (lambda r: (_ for _ in ()).throw(r) if r else None)(next(seq)))
    monkeypatch.setattr(os, "WNOHANG", 1, raising=False)
    monkeypatch.setattr(os, "waitpid", lambda p, f: (_ for _ in ()).throw(ChildProcessError()), raising=False)
    import io
    monkeypatch.setattr(SV, "open", lambda path, *a, **kw: io.BytesIO(b"garbage"), raising=False)
    assert SV.pid_alive(4242) is False
