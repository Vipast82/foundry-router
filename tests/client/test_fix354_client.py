"""v0.181.354 fix round 1, the client's side.

C354-3: Rojo's port owner check read a listener whose process had just ended (psutil's
NoSuchProcess: a Rojo that just restarted) as another account's, and refused it; now the check
runs once more after a short pause, and on that second read a process that has ended is gone.
A Rojo adopted at start (this account's listener found before our start) is checked on
adoption and then on the same 60 s cycle as one the client started: another account's listener
beside it stops it (only the pid adopted, never the port's new owner).
F1: that adopted pid is ended only while a process with it and the create time read at the
adoption still exists and still listens on the port (Windows reuses pids).
C354-5: config.save wrote through one fixed temporary name, so two saves at once (the running
client's and account-setup's `workstation settings`) could rename each other's half-written
file; each save now has a temporary file of its own, removed when the save fails.

Through the entry points: rojo_port_check itself (a stand-in psutil, and real psutil's
exception for a process this test started and ended), the component manager's step (adoption
and its later checks, with every kill recorded), and config.save from threads."""
import subprocess
import sys
import threading
import tomllib

import pytest

from foundry_client import config
from foundry_client import manager as M
from foundry_client.components import rojo_port_check as REAL_CHECK   # before conftest's stand-in
from foundry_client.manager import Manager
from tests.client.test_relay_rojo_d62b_v354 import ME, Clock, FakePs, _Conn, cfg  # noqa: F401

PORT = 34872


class SeqPs(FakePs):
    """FakePs whose listener lists change from one read to the next (the last one stays)."""

    def __init__(self, reads, procs, **kw):
        super().__init__(reads[0], procs, **kw)
        self.reads = list(reads)

    def net_connections(self, kind="tcp"):
        conns = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        return list(conns)


PROCS = {10: ME, 20: {"name": "rokit.exe", "user": "SLOT\\lanes", "kids": [21]},
         21: {"name": "rojo.exe", "user": "SLOT\\lanes"},
         30: {"name": "rojo.exe", "user": "SLOT\\lanes"},
         40: {"name": "evil.exe", "user": "SLOT\\studio"}}


def test_a_listener_that_just_ended_is_read_again_and_then_gone():
    naps = []
    nap = naps.append
    # the old Rojo (77) has ended; on the second read the new one (30, this account) listens
    v, why = REAL_CHECK(PORT, None, ps=SeqPs([[_Conn(77, PORT)], [_Conn(30, PORT)]], PROCS),
                        sleep=nap)
    assert (v, why) == ("account", "pid 30 (rojo.exe) of this account") and naps == [0.5]
    # ... and nobody listens any more: free
    naps.clear()
    assert REAL_CHECK(PORT, None, ps=SeqPs([[_Conn(77, PORT)], []], PROCS), sleep=nap) \
        == ("free", "") and naps == [0.5]
    # still listed on the second read: gone, beside ours (the shim's child) -> ours
    naps.clear()
    assert REAL_CHECK(PORT, 20, ps=FakePs([_Conn(21, PORT), _Conn(77, PORT)], PROCS),
                      sleep=nap) == ("ours", "") and naps == [0.5]
    # only ended listeners left: a warning (unknown), never a refusal
    naps.clear()
    v, why = REAL_CHECK(PORT, None, ps=FakePs([_Conn(77, PORT), _Conn(78, PORT)], PROCS),
                        sleep=nap)
    assert v == "unknown" and why == (f"the listener(s) on port {PORT} (pid 77, 78) ended while "
                                      "they were read") and naps == [0.5]
    # another account's listener is still refused after the second read (only one retry)
    naps.clear()
    v, why = REAL_CHECK(PORT, None, ps=FakePs([_Conn(7, PORT), _Conn(40, PORT)], PROCS),
                        sleep=nap)
    assert v == "other" and why == "pid 40 (evil.exe) of the account SLOT\\studio"
    assert naps == [0.5]
    # nothing ended: no pause at all
    naps.clear()
    assert REAL_CHECK(PORT, 30, ps=FakePs([_Conn(30, PORT)], PROCS), sleep=nap) == ("ours", "")
    assert naps == []


def test_a_process_that_ends_between_the_reads_is_gone_too():
    class Ends(FakePs):
        def Process(self, pid=None):
            p = super().Process(pid)
            if pid == 30:
                ps = self

                def username():
                    raise ps.NoSuchProcess(30)
                p.username = username
            return p
    v, why = REAL_CHECK(PORT, None, ps=Ends([_Conn(30, PORT)], PROCS), sleep=lambda s: None)
    assert v == "unknown" and "(pid 30) ended" in why


def test_a_process_that_cannot_be_opened_for_another_reason_is_still_not_adopted():
    class Denied(FakePs):
        def Process(self, pid=None):
            if pid == 50:
                raise self.AccessDenied(50)
            return super().Process(pid)
    naps = []
    v, why = REAL_CHECK(PORT, None, ps=Denied([_Conn(50, PORT)], PROCS), sleep=naps.append)
    assert v == "other" and "pid 50 (?) of another account" in why and naps == []


def test_real_psutil_no_such_process_is_read_as_gone():
    """A process this test started and ended stands for the Rojo that just restarted: its pid
    is listed as the listener; real psutil reads it (NoSuchProcess)."""
    psutil = pytest.importorskip("psutil")
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait(30)
    dead = p.pid

    class Real:
        CONN_LISTEN = "LISTEN"
        NoSuchProcess = psutil.NoSuchProcess
        Process = staticmethod(psutil.Process)

        def __init__(self):
            self.reads = 0

        def net_connections(self, kind="tcp"):
            self.reads += 1
            return [_Conn(dead, PORT)]
    if psutil.pid_exists(dead):
        pytest.skip("the ended process's pid was taken again")
    ps = Real()
    v, why = REAL_CHECK(PORT, None, ps=ps, sleep=lambda s: None)
    assert v == "unknown" and f"(pid {dead}) ended" in why and ps.reads == 2


# ------------------------------------------------------------------ the adopted Rojo


def _adopting_manager(cfg, monkeypatch, owners):
    """A manager whose Rojo answers before the client starts one (so it is adopted); its port
    guard's verdicts come from `verdicts` (a list the test changes); `owners` gives what the
    port's owner lookup returns at each call. Kills and pid checks are recorded, never real."""
    clock = Clock()
    m = Manager(cfg, clock=clock)
    pr = m.procs["rojo"]
    port = pr.spec.port
    verdicts = [("account", "pid 4321 (rojo.exe) of this account")]
    calls, kills, alive = [], [], {4321}
    pr.spec.health = lambda: (True, f"port {port}, session 0123abcd")
    pr.spec.port_guard = lambda own=None: calls.append(own) or verdicts[0]
    pr.spec.owner_pid = lambda: owners.pop(0) if len(owners) > 1 else owners[0]
    launched = []
    m.popen = lambda *a, **kw: launched.append(a) or (_ for _ in ()).throw(OSError("no"))

    # fix F1: the processes psutil sees (pid -> create time) and who listens on the port
    fps = IdPs({4321: 111.5}, [_Conn(4321, port)])
    m.fake_ps = fps
    monkeypatch.setattr(M, "_psutil", lambda: fps)

    def kill(pid, p, tree=True):
        kills.append(pid)
        alive.discard(pid)
    monkeypatch.setattr(M.Manager, "_kill_pid", staticmethod(kill))
    monkeypatch.setattr(M, "pid_alive", lambda pid: pid in alive)
    return m, pr, port, clock, verdicts, calls, kills, launched


class IdPs:
    """psutil's calls the manager makes for fix F1: a process's create time and the TCP
    listeners (both changed by the test)."""
    CONN_LISTEN = "LISTEN"

    class NoSuchProcess(Exception):
        pass

    def __init__(self, ctimes, conns):
        self.ctimes, self.conns = ctimes, conns

    def Process(self, pid=None):
        if pid not in self.ctimes:
            raise self.NoSuchProcess(pid)
        t = self.ctimes[pid]
        return type("P", (), {"create_time": lambda self: t})()

    def net_connections(self, kind="tcp"):
        return list(self.conns)


def test_an_adopted_rojo_is_checked_on_adoption_and_then_every_60_s(cfg, monkeypatch):
    m, pr, port, clock, verdicts, calls, kills, launched = \
        _adopting_manager(cfg, monkeypatch, owners=[4321, 5555])
    m.start("rojo")
    assert pr.adopted and pr.state == "running" and "started outside the client" in pr.detail
    assert calls == [None] and pr.guard_at == clock.t and pr.guard_pid == 4321
    clock.t += 10
    m.step()
    assert calls == [None]                               # not at every step
    clock.t += 55
    m.step()
    assert calls == [None, None] and pr.adopted and pr.state == "running"
    assert pr.guard_at == clock.t
    # another account's process now listens beside it (e.g. on [::1])
    verdicts[0] = ("other", "pid 5555 (squat.exe) of the account SLOT\\old")
    clock.t += 30
    m.step()
    assert len(calls) == 2 and pr.adopted                 # the cycle is 60 s
    clock.t += 30
    m.step()
    want = (f"Rojo stopped: port {port} is also listened on by pid 5555 (squat.exe) of the "
            "account SLOT\\old, which is not this client's Rojo; end that process (or free the "
            "port) and the client starts it again")
    assert kills == [4321]                               # the adopted pid, never the port's owner
    assert not pr.adopted and pr.state == "error" and pr.detail == want
    assert m.status("rojo")["detail"] == want
    assert [e["text"] for e in m.events if "5555" in e["text"]] == [want]
    assert any(e["text"] == "stopped by the port check (see the note before)" for e in m.events)
    assert (m.log_dir / "rojo.log").read_text(encoding="utf-8").count(want) == 1
    # the next try: never adopted again and ours never starts beside it
    clock.t += 31
    m.step()
    assert not pr.adopted and pr.p is None and not launched and pr.state == "error"
    assert pr.detail.startswith(f"Rojo not started: port {port} is also listened on by pid 5555")
    assert kills == [4321]


def test_an_adopted_rojo_whose_pid_was_not_found_is_not_ended_blindly(cfg, monkeypatch):
    m, pr, port, clock, verdicts, calls, kills, launched = \
        _adopting_manager(cfg, monkeypatch, owners=[None, 5555])
    m.start("rojo")
    assert pr.adopted and pr.guard_pid is None
    verdicts[0] = ("other", "pid 5555 (squat.exe) of the account SLOT\\old")
    clock.t += 60
    m.step()
    assert kills == [] and not pr.adopted and pr.state == "error"
    assert any("could not be found to stop it; end it by hand" in e["text"] for e in m.events)


def test_an_adopted_rojo_with_a_check_that_cannot_tell_keeps_running(cfg, monkeypatch):
    m, pr, port, clock, verdicts, calls, kills, launched = \
        _adopting_manager(cfg, monkeypatch, owners=[4321])
    m.start("rojo")
    verdicts[0] = ("unknown", "psutil is not installed")
    clock.t += 60
    m.step()
    assert pr.adopted and pr.state == "running" and kills == [] and len(calls) == 2
    assert any(e["text"] == f"Rojo: the owner of port {port} was not checked: psutil is not "
               "installed" for e in m.events)


# fix F1: the adopted pid is ended only while it is still the same process (create time) and
# it still listens on Rojo's port


def _refused_after_adoption(cfg, monkeypatch):
    m, pr, port, clock, verdicts, calls, kills, launched = \
        _adopting_manager(cfg, monkeypatch, owners=[4321, 5555])
    m.start("rojo")
    assert pr.adopted and pr.guard_pid == 4321 and pr.guard_ctime == 111.5
    verdicts[0] = ("other", "pid 5555 (squat.exe) of the account SLOT\\old")
    return m, pr, port, clock, kills


def test_an_adopted_pid_taken_by_another_process_is_never_ended(cfg, monkeypatch):
    m, pr, port, clock, kills = _refused_after_adoption(cfg, monkeypatch)
    # the adopted Rojo ended; Windows gave its pid to a lane's git (another create time),
    # which even listens on the port
    m.fake_ps.ctimes[4321] = 999.25
    clock.t += 60
    m.step()
    assert kills == [] and not pr.adopted and pr.state == "error"
    assert pr.guard_pid is None and pr.guard_ctime is None
    assert any("pid 4321 could not be confirmed as the process started outside the client"
               in e["text"] and "end that process by hand" in e["text"] for e in m.events)
    assert not any(e["text"] == "stopped by the port check (see the note before)"
                   for e in m.events)


def test_an_adopted_pid_whose_create_time_cannot_be_read_is_never_ended(cfg, monkeypatch):
    m, pr, port, clock, kills = _refused_after_adoption(cfg, monkeypatch)
    del m.fake_ps.ctimes[4321]                 # psutil: no such process (or denied) now
    clock.t += 60
    m.step()
    assert kills == [] and not pr.adopted
    assert any("pid 4321 could not be confirmed" in e["text"] for e in m.events)


def test_the_same_adopted_process_still_listening_is_ended(cfg, monkeypatch):
    m, pr, port, clock, kills = _refused_after_adoption(cfg, monkeypatch)
    m.fake_ps.conns.append(_Conn(5555, port))   # the other account's listener beside it
    clock.t += 60
    m.step()
    assert kills == [4321] and not pr.adopted and pr.state == "error"
    assert any(e["text"] == "stopped by the port check (see the note before)" for e in m.events)


def test_the_same_adopted_process_no_longer_listening_is_not_ended(cfg, monkeypatch):
    m, pr, port, clock, kills = _refused_after_adoption(cfg, monkeypatch)
    # same pid and create time, but only the other account's process listens now
    m.fake_ps.conns[:] = [_Conn(5555, port), _Conn(4321, port + 1)]
    clock.t += 60
    m.step()
    assert kills == [] and not pr.adopted and pr.state == "error"
    assert any(f"(pid 4321) no longer listens on port {port}" in e["text"]
               and "end it by hand" in e["text"] for e in m.events)


def test_an_adoption_without_psutil_ends_nothing(cfg, monkeypatch):
    m, pr, port, clock, verdicts, calls, kills, launched = \
        _adopting_manager(cfg, monkeypatch, owners=[4321, 5555])
    monkeypatch.setattr(M, "_psutil", lambda: None)
    m.start("rojo")
    assert pr.guard_pid == 4321 and pr.guard_ctime is None
    verdicts[0] = ("other", "pid 5555 (squat.exe) of the account SLOT\\old")
    clock.t += 60
    m.step()
    assert kills == [] and not pr.adopted
    assert any("pid 4321 could not be confirmed" in e["text"] for e in m.events)


def test_the_real_helpers_read_this_process():
    """The helpers with real psutil: this test's own process has a create time; a pid that
    listens on no port is not read as listening."""
    psutil = pytest.importorskip("psutil")
    import os
    me = os.getpid()
    assert M._create_time(me) == pytest.approx(psutil.Process(me).create_time())
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait(30)
    if not psutil.pid_exists(p.pid):
        assert M._create_time(p.pid) is None
    assert M._listens_on(me, None) is None
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert M._listens_on(me, port) is True
        assert M._listens_on(me, port + 1 if port < 65535 else port - 1) is False
    finally:
        s.close()


# ------------------------------------------------------------------ C354-5: config.save


def _variant(base, n):
    import copy
    c = copy.deepcopy(base)
    c["studio"]["place_id"] = 1000 + n
    c["studio"]["universe_id"] = 2000 + n
    return c


def test_two_saves_at_once_leave_a_whole_file_and_no_temporary_files(cfg, tmp_path):
    path = tmp_path / "conf" / "client.toml"
    config.save(cfg, path)
    a, b = _variant(cfg, 1), _variant(cfg, 2)
    errors, bad = [], []
    stop = threading.Event()
    gate = threading.Barrier(3)

    def saver(c):
        gate.wait()
        try:
            for _ in range(40):
                config.save(c, path)
        except Exception as e:                           # noqa: BLE001
            errors.append(repr(e))

    def reader():
        # a reader now and then (place_from_disk before a save): on Windows a file held open
        # cannot be renamed over, so a reader that never let go would starve every save
        gate.wait()
        while not stop.wait(0.005):
            try:
                with open(path, "rb") as f:
                    tomllib.load(f)
            except PermissionError:                      # Windows: a rename at that moment
                continue
            except Exception as e:                       # noqa: BLE001 (a half-written file)
                bad.append(repr(e))
    ts = [threading.Thread(target=saver, args=(a,)), threading.Thread(target=saver, args=(b,))]
    rt = threading.Thread(target=reader)
    for t in ts + [rt]:
        t.start()
    for t in ts:
        t.join(120)
    stop.set()
    rt.join(30)
    assert not errors and not bad, (errors, bad)
    got = config.load(path)
    assert (got["studio"]["place_id"], got["studio"]["universe_id"]) in ((1001, 2001),
                                                                       (1002, 2002))
    assert sorted(x.name for x in path.parent.iterdir()) == ["client.toml"]


def test_a_failed_save_removes_its_temporary_file_and_keeps_the_old_one(cfg, tmp_path,
                                                                        monkeypatch):
    path = tmp_path / "client.toml"
    config.save(_variant(cfg, 1), path)
    before = path.read_bytes()

    def boom(data, f):
        f.write(b"[studio]\nplace_")
        raise RuntimeError("disk full")
    monkeypatch.setattr(config.tomli_w, "dump", boom)
    with pytest.raises(RuntimeError):
        config.save(_variant(cfg, 2), path)
    assert path.read_bytes() == before
    assert sorted(x.name for x in tmp_path.iterdir() if "client.toml" in x.name) == ["client.toml"]


def test_a_rename_that_keeps_failing_gives_up_and_cleans_up(cfg, tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    config.save(_variant(cfg, 1), path)
    before = path.read_bytes()
    tries, naps = [], []

    def held(src, dst):
        tries.append(dst)
        raise PermissionError("held by a reader")
    monkeypatch.setattr(config.os, "replace", held)
    monkeypatch.setattr(config.time, "sleep", naps.append)
    with pytest.raises(PermissionError):
        config.save(_variant(cfg, 2), path)
    assert len(tries) == 40 and len(naps) == 39 and path.read_bytes() == before
    assert sorted(x.name for x in tmp_path.iterdir() if "client.toml" in x.name) == ["client.toml"]


def test_a_rename_held_for_a_moment_is_tried_again(cfg, tmp_path, monkeypatch):
    path = tmp_path / "client.toml"
    config.save(_variant(cfg, 1), path)
    real, tries = config.os.replace, []

    def once(src, dst):
        tries.append(dst)
        if len(tries) < 3:
            raise PermissionError("held")
        return real(src, dst)
    monkeypatch.setattr(config.os, "replace", once)
    monkeypatch.setattr(config.time, "sleep", lambda s: None)
    config.save(_variant(cfg, 2), path)
    assert len(tries) == 3 and config.load(path)["studio"]["place_id"] == 1002
    assert sorted(x.name for x in tmp_path.iterdir() if "client.toml" in x.name) == ["client.toml"]
