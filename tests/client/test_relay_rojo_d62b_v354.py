"""v0.181.354 (D62 part 2), the client's side.

B-06: the Studio MCP relay's `reopen` opens only the place of the Studio account's own client
settings (client.toml, written by account-setup.ps1 from the reseed's pull): a request naming
another place or universe is refused before anything runs and counted with the relay's refused
calls; a request naming none uses the settings'; settings with no place refuse every reopen. The
caller's never-open list is no longer read (the client's own applies).
B-15: the relay's first line has 2 s and 64 connections may be sending theirs.
D65/B-12: the client checks who listens on Rojo's port: another account's process is never
adopted and ours is not started beside it; a listener that is not ours after our start stops
ours. Without psutil (or when it cannot tell) a warning, and the client goes on.

Everything goes through the entry points: the relay with the connector (R.reopen, R.ping) and
raw sockets, the client's own relay start (_start), the component manager's step with real
processes it launches (python listeners standing in for rojo) and real psutil, plus a stand-in
psutil for another account (no second account is made on this PC)."""
import copy
import json
import os
import socket
import subprocess
import sys
import time

import pytest

from foundry_client import components as C
from foundry_client import config, secrets
from foundry_client import manager as M
from foundry_client import mcp_relay as R
from foundry_client import studio as ST
from foundry_client.components import rojo_port_check as REAL_CHECK   # before conftest's stand-in
from foundry_client.manager import Manager
from tests.client.test_studio_slot_w2b_v345 import FakeStudio, Mgr, _reopener, _settings


def _server(tmp_path, ops=None, **kw):
    return R.RelayServer(tmp_path / "relay" / "r.json", locker=lambda p, *a: "",
                         log=lambda s: None, ops=ops, **kw).start()


def _env(tmp_path, place=None, universe=None, never=""):
    parts = "roblox-studio:1+launchmode:edit+task:EditPlace"
    if place is not None:
        parts += f"+placeId:{place}"
    if universe is not None:
        parts += f"+universeId:{universe}"
    p = tmp_path / "slot.env"
    p.write_text(f"STUDIO_OPEN='{parts}'\nROJO_NEVER_PLACE_IDS='{never}'\n", encoding="utf-8")
    return str(p)


def _relay_with_reopen(tmp_path, st=None, be=None):
    be = be or FakeStudio()
    reopen = _reopener(tmp_path, be, st=st)
    ops = {}
    srv = _server(tmp_path, ops=ops)
    ops["reopen"] = R.reopen_op(Mgr(reopen), poll=0.01, count=srv._count_refusal)
    ops["ping"] = lambda hello, gone=None: R.ping_op(hello, gone, relay=srv)
    return srv, reopen, be


def _launches(be):
    return [c for c in be.calls if c[0] == "launch"]


# ------------------------------------------------------------------ B-06: the reopen's place

def test_a_reopen_naming_the_settings_place_opens_it_from_the_clients_own_settings(tmp_path):
    srv, reopen, be = _relay_with_reopen(tmp_path, st=_settings(place_id=5, universe_id=6,
                                                                never_place_ids=[9]))
    out = []
    try:
        rc = R.reopen(str(srv.file), _env(tmp_path, 5, 6, "77 88"), task="T1",
                      out=out.append, err=out.append)
    finally:
        srv.stop()
    assert rc == 0 and out[-1].startswith("studio-reopen: Studio is back"), out
    assert _launches(be) == [("launch", ST.launch_uri(_settings(place_id=5, universe_id=6)))]
    job = list(reopen.jobs.values())[-1]
    assert job["force"] is True and "overrides" not in job      # nothing taken from the caller
    assert srv.status()["tools_refused"] == 0


def test_a_reopen_naming_no_place_uses_the_settings_place(tmp_path):
    srv, reopen, be = _relay_with_reopen(tmp_path)
    out = []
    try:
        rc = R.reopen(str(srv.file), str(tmp_path / "none.env"), out=out.append, err=out.append)
    finally:
        srv.stop()
    assert rc == 0, out
    assert _launches(be) == [("launch", ST.launch_uri(_settings()))]       # 111 / 222


@pytest.mark.parametrize("place,universe,key", [(999, 222, "place_id"), (111, 999, "universe_id"),
                                                (999, None, "place_id"), (None, 999, "universe_id")])
def test_a_reopen_naming_another_place_is_refused_and_counted(tmp_path, place, universe, key):
    """The new owner's LIVE place sent by lanes code after a move (B-06): refused before any
    reopen, so Studio is neither closed nor opened; the Lead sees it through the ping's counts
    (foundry-slot status's relay-tools line)."""
    srv, reopen, be = _relay_with_reopen(tmp_path)
    out, pings = [], []
    try:
        rc = R.reopen(str(srv.file), _env(tmp_path, place, universe), out=out.append,
                      err=out.append)
        assert R.ping(str(srv.file), out=pings.append, err=pings.append) == 0
    finally:
        srv.stop()
    assert rc == 2, out
    assert out[-1].startswith(f"mcp-relay: refused: the request names {key} ") and \
        "not the place this slot's Studio client is set to" in out[-1], out
    assert not be.calls and not reopen.jobs                       # nothing closed or opened
    st = srv.status()
    assert st["tools_refused"] == 1 and st["refused_tools"] == ["reopen"]
    assert pings[-1] == "relay-tools: limited, 1 refused (last: reopen)"
    # the coordinator's parse keeps the name (slotkeep.parse_status)
    from foundry_coordinator import slotkeep
    got = slotkeep.parse_status(pings[-1])
    assert got.get("relay_tools") == {"limited": True, "refused": 1, "names": ["reopen"]}


def test_place_ids_that_are_not_whole_numbers_are_refused_and_counted(tmp_path):
    srv, reopen, be = _relay_with_reopen(tmp_path)
    try:
        info = json.loads(srv.file.read_text(encoding="utf-8"))
        for bad in ({"place_id": "111"}, {"place_id": True}, {"place_id": 111.0},
                    {"universe_id": [222]}, {"place_id": -111}):
            s = socket.create_connection(("127.0.0.1", info["port"]), timeout=5)
            s.sendall((json.dumps({"v": 1, "token": info["token"], "op": "reopen", **bad})
                       + "\n").encode())
            reply = json.loads(s.makefile("rb").readline())
            s.close()
            assert reply["ok"] is False and "state" not in reply, (bad, reply)
            assert "not the place this slot's Studio client is set to" in reply["error"]
        # an explicit null is "not named": the settings' place
        s = socket.create_connection(("127.0.0.1", info["port"]), timeout=5)
        s.sendall((json.dumps({"v": 1, "token": info["token"], "op": "reopen",
                               "place_id": None, "universe_id": None}) + "\n").encode())
        assert json.loads(s.makefile("rb").readline())["ok"] is True
        s.close()
    finally:
        srv.stop()
    assert srv.status()["tools_refused"] == 5
    assert _launches(be) == [("launch", ST.launch_uri(_settings()))]


def test_settings_with_no_place_refuse_every_reopen_naming_the_reseed(tmp_path):
    for st in (_settings(place_id=0), _settings(universe_id=0), _settings(place_id="111")):
        srv, reopen, be = _relay_with_reopen(tmp_path, st=st)
        out = []
        try:
            for env in (_env(tmp_path, 111, 222), str(tmp_path / "none.env")):
                assert R.reopen(str(srv.file), env, out=out.append, err=out.append) == 2
                assert out[-1] == ("mcp-relay: refused: the Studio client's settings name no "
                                   "place: run the reseed (account-setup writes the slot's "
                                   "place into them)"), out
        finally:
            srv.stop()
        assert not be.calls and srv.status()["tools_refused"] == 0   # a setup gap, not a call


def test_the_clients_never_list_applies_and_the_callers_is_not_read(tmp_path):
    # the settings' own place on the settings' never list: the job refuses it (fails closed)
    srv, reopen, be = _relay_with_reopen(tmp_path, st=_settings(never_place_ids=[111]))
    out = []
    try:
        assert R.reopen(str(srv.file), _env(tmp_path, 111, 222), out=out.append,
                        err=out.append) == 1
        assert "never_place_ids" in out[-1] and not _launches(be)
    finally:
        srv.stop()
    # a caller's never list naming the place changes nothing: only the client's list counts
    srv, reopen, be = _relay_with_reopen(tmp_path)
    try:
        assert R.reopen(str(srv.file), _env(tmp_path, 111, 222, "111 5"), out=out.append,
                        err=out.append) == 0
    finally:
        srv.stop()
    assert _launches(be) == [("launch", ST.launch_uri(_settings()))]


def test_the_reopen_reads_the_settings_at_each_request(tmp_path):
    """account-setup rewrites client.toml at a change of user (and -PlaceOnly at every reseed);
    the running client's settings in memory are not reloaded, so the next reopen reads the file
    itself (fix round 1: the in-memory settings stay at 5/6 here; the real Manager's reader is
    tested in test_relay_fix354_place.py)."""
    f = tmp_path / "client.toml"

    def write(place, universe):
        import tomli_w
        f.write_bytes(tomli_w.dumps({"studio": _settings(place_id=place,
                                                         universe_id=universe)}).encode())
    write(5, 6)
    be = FakeStudio()
    reopen = _reopener(tmp_path, be, st=_settings(place_id=5, universe_id=6))
    reopen.read_place = lambda: config.peek(f)["studio"]
    run = R.reopen_op(Mgr(reopen), poll=0.01)
    assert run({"place_id": 5, "universe_id": 6})["ok"] is True
    write(7, 8)
    out = run({"place_id": 5, "universe_id": 6})
    assert out["ok"] is False and "state" not in out and "(7)" in out["error"]
    out = run({"place_id": 7, "universe_id": 8})
    assert out["ok"] is True, out
    assert _launches(be)[-1] == ("launch", ST.launch_uri(_settings(place_id=7, universe_id=8)))


def test_studio_itself_refuses_an_override_naming_another_place(tmp_path):
    be = FakeStudio(asks=False)
    reopen = _reopener(tmp_path, be)
    job = reopen.start(task="x", wait=True, force=True, overrides={"place_id": 999})
    assert job["state"] == "failed" and "not this client's own (111)" in job["result"]
    assert not _launches(be)


def test_the_clients_relay_start_wires_the_reopen_count_and_the_ping(tmp_path, monkeypatch):
    """The client's own start (_start) with the real relay: the ping it adds after the relay
    exists reaches the relay (v0.181.352 added it to a table the relay had copied, so a slot's
    `foundry-slot status` read "older than v0.181.346 ... not limited"), and the reopen counts
    its refusals there."""
    monkeypatch.setattr(R, "lock_file", lambda p, *a: "")          # no ACL change on this PC
    be = FakeStudio()
    mgr = Mgr(_reopener(tmp_path, be))
    f = tmp_path / "relay" / "mcp-relay.json"
    notes = []
    assert R._start(mgr, {"studio": {"mcp_relay_file": str(f)}}, notes.append), notes
    out = []
    try:
        assert set(mgr.mcp_relay.ops) == {"reopen", "ping"}
        assert R.reopen(str(f), _env(tmp_path, 999, 222), out=out.append, err=out.append) == 2
        assert R.ping(str(f), out=out.append, err=out.append) == 0
    finally:
        mgr.mcp_relay.stop()
    assert out[-2].startswith("relay: the Studio account's client answers (Foundry ")
    assert out[-1] == "relay-tools: limited, 1 refused (last: reopen)"


# ------------------------------------------------------------------ B-15: the handshake

def test_the_first_line_has_two_seconds_and_64_may_wait():
    assert R.HANDSHAKE_S == 2.0 and R.MAX_HANDSHAKES == 64
    assert R.ASK_S == 10.0                       # the connector's own waits are unchanged


def test_silent_connections_are_cut_after_two_seconds_and_a_ping_still_gets_through(tmp_path):
    srv = _server(tmp_path, ops={"ping": R.ping_op})
    held = []
    try:
        t0 = time.monotonic()
        for _ in range(R.MAX_HANDSHAKES - 1):            # all but one slot held, sending nothing
            held.append(socket.create_connection(("127.0.0.1", srv.port), timeout=10))
        time.sleep(0.3)
        out = []
        assert R.ping(str(srv.file), out=out.append, err=out.append) == 0, out
        # one more than the slots while they wait: closed at once
        held.append(socket.create_connection(("127.0.0.1", srv.port), timeout=10))
        extra = socket.create_connection(("127.0.0.1", srv.port), timeout=10)
        time.sleep(0.3)
        extra.settimeout(5)
        assert extra.recv(100) == b""
        extra.close()
        a = held[0]
        a.settimeout(10)
        got = a.recv(4096)
        took = time.monotonic() - t0
        assert b"bad first line" in got, got
        assert 1.5 < took < 4.0, took
    finally:
        for s in held:
            s.close()
        srv.stop()


# ------------------------------------------------------------------ D65/B-12: Rojo's port

class _Conn:
    def __init__(self, pid, port, status="LISTEN"):
        self.pid, self.status = pid, status
        self.laddr = type("A", (), {"port": port})()


class FakePs:
    """psutil's few calls: listeners, processes (name, account, children)."""
    CONN_LISTEN = "LISTEN"

    class AccessDenied(Exception):
        pass

    class NoSuchProcess(Exception):          # v0.181.354 (C354-3): psutil's "it has ended"
        pass

    def __init__(self, conns, procs, me=10, fail=None):
        self.conns, self.procs, self.me, self.fail = conns, procs, me, fail

    def net_connections(self, kind="tcp"):
        if self.fail:
            raise self.fail
        return list(self.conns)

    def Process(self, pid=None):
        ps = self
        pid = self.me if pid is None else pid
        if pid not in self.procs:
            raise ps.NoSuchProcess(pid)
        info = self.procs[pid]

        class P:
            def name(self):
                return info["name"]

            def username(self):
                if info.get("user") is None:
                    raise ps.AccessDenied()
                return info["user"]

            def children(self, recursive=False):
                return [type("K", (), {"pid": k})() for k in info.get("kids", [])]
        return P()


ME = {"name": "python.exe", "user": "SLOT\\lanes"}


def test_the_port_check_verdicts():
    procs = {10: ME, 20: {"name": "rokit.exe", "user": "SLOT\\lanes", "kids": [21]},
             21: {"name": "rojo.exe", "user": "SLOT\\lanes"},
             30: {"name": "rojo.exe", "user": "SLOT\\lanes"},
             40: {"name": "evil.exe", "user": "SLOT\\studio"},
             50: {"name": "svchost.exe", "user": None}}
    chk = lambda conns, own=None, **kw: REAL_CHECK(34872, own, ps=FakePs(conns, procs, **kw))
    assert chk([]) == ("free", "")
    assert chk([_Conn(21, 1), _Conn(21, 34872, "ESTABLISHED")]) == ("free", "")
    # the Rokit shim's child listens (on two addresses): ours
    assert chk([_Conn(21, 34872), _Conn(21, 34872)], own=20) == ("ours", "")
    assert chk([_Conn(30, 34872)], own=30) == ("ours", "")
    v, why = chk([_Conn(30, 34872)])
    assert v == "account" and why == "pid 30 (rojo.exe) of this account"
    v, why = chk([_Conn(21, 34872), _Conn(30, 34872)], own=20)
    assert v == "account" and "pid 30" in why
    v, why = chk([_Conn(21, 34872), _Conn(40, 34872)], own=20)
    assert v == "other" and why == "pid 40 (evil.exe) of the account SLOT\\studio"
    v, why = chk([_Conn(50, 34872)])
    assert v == "other" and "pid 50 (svchost.exe) of another account (its owner cannot be read" in why
    v, why = chk([_Conn(None, 34872)])
    assert v == "unknown" and "cannot see" in why
    v, why = chk([_Conn(30, 34872)], fail=PermissionError("no"))
    assert v == "unknown" and "could not be read (PermissionError)" in why
    v, why = REAL_CHECK(34872, None, ps=FakePs([_Conn(30, 34872)], {30: procs[30]}, me=99))
    assert v == "unknown" and "own name" in why
    # v0.181.354 (C354-3): a listener whose process has ended by the time it is read (still
    # listed after the second read) is gone, never another account's: a warning, not a refusal
    v, why = REAL_CHECK(34872, None, ps=FakePs([_Conn(77, 34872)], procs), sleep=lambda s: None)
    assert v == "unknown" and "pid 77) ended while they were read" in why


def test_without_psutil_the_check_cannot_tell(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)                # import psutil fails
    v, why = REAL_CHECK(34872)
    assert v == "unknown" and "psutil is not installed" in why


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


LISTEN = ("import socket, sys, time\n"
          "s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(16)\n"
          "t0 = time.time()\n"
          "while time.time() - t0 < 120:\n"
          "    s.accept()[0].close()\n")
PARENT = ("import subprocess, sys\n"
          "subprocess.run([sys.executable, '-c', sys.argv[2], sys.argv[1]])\n")


def _real_kill(pid, p):
    """Only this test's own children (conftest stands in for every kill)."""
    M.REAL_KILL_PID.__func__(pid, p)
    p.wait(10)


def _listening(port) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


def _wait(fn, s=15.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < s:
        if fn():
            return True
        time.sleep(0.1)
    return False


def test_the_port_check_with_real_processes_on_this_pc():
    port = _free_port()
    assert REAL_CHECK(port) == ("free", "")
    me = socket.socket()
    me.bind(("127.0.0.1", port))
    me.listen(1)
    try:
        assert REAL_CHECK(port, os.getpid()) == ("ours", "")
        v, why = REAL_CHECK(port)
        assert v == "account" and why.startswith(f"pid {os.getpid()} (") and "of this account" in why
    finally:
        me.close()
    port = _free_port()
    # a parent (as a Rokit shim) whose child listens; this test's own process is their parent
    p = subprocess.Popen([sys.executable, "-c", PARENT, str(port), LISTEN])
    try:
        assert _wait(lambda: REAL_CHECK(port)[0] != "free")
        assert REAL_CHECK(port, p.pid) == ("ours", "")
        v, why = REAL_CHECK(port)
        assert v == "account" and f"pid {p.pid} " not in why     # the child listens, not the shim
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            assert REAL_CHECK(port, other.pid)[0] == "account"   # not that process's child
        finally:
            _real_kill(other.pid, other)
    finally:
        _real_kill(p.pid, p)                             # the shim and its child


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(secrets, "_kr", lambda: None)
    c = copy.deepcopy(config.DEFAULTS)
    (tmp_path / "game").mkdir()
    (tmp_path / "profiles").mkdir()
    c["client"]["state_dir"] = str(tmp_path / "state")
    c["workspace"].update(game=str(tmp_path / "game"), profiles=str(tmp_path / "profiles"))
    for n in c["components"]:
        c["components"][n]["enabled"] = False
    c["components"]["rojo"].update(enabled=True, path=sys.executable, port=_free_port())
    config.save(c)
    return c


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _rojo_manager(cfg, monkeypatch, script=LISTEN, guard=None):
    """A manager whose Rojo is a real python process (a listener standing in for rojo) on a
    free port; its health is the port being open. The real port check and kills (conftest
    stands in for both): only this test's own processes and ports are read or ended."""
    monkeypatch.setattr(C, "rojo_port_check", REAL_CHECK)
    monkeypatch.setattr(M.Manager, "_kill_pid", M.REAL_KILL_PID)
    clock = Clock()
    m = Manager(cfg, clock=clock)
    pr = m.procs["rojo"]
    port = pr.spec.port
    pr.spec.argv = [sys.executable, "-c", script, str(port)]
    if guard is not None:
        pr.spec.port_guard = guard
    pr.spec.health = lambda: (_listening(port), f"port {port}")
    return m, pr, port, clock


def _stop(pr):
    if pr.p is not None and pr.p.poll() is None:
        _real_kill(pr.p.pid, pr.p)


def test_the_rojo_spec_checks_its_own_port(cfg, monkeypatch):
    seen = []
    monkeypatch.setattr(C, "rojo_port_check", lambda port, own=None: seen.append((port, own))
                        or ("free", ""))
    spec = C.build(cfg)["rojo"]
    assert spec.port_guard() == ("free", "") and spec.port_guard(77) == ("free", "")
    assert seen == [(spec.port, None), (spec.port, 77)]
    assert all(C.build(cfg)[n].port_guard is None for n in C.build(cfg) if n != "rojo")


def test_our_rojo_alone_on_its_port_runs_and_is_checked_again_later(cfg, monkeypatch):
    m, pr, port, clock = _rojo_manager(cfg, monkeypatch)
    calls = []
    real = pr.spec.port_guard
    pr.spec.port_guard = lambda own=None: calls.append(own) or real(own)
    try:
        m.start("rojo")
        assert _wait(lambda: (m.step(), pr.guard_at and pr.state == "running")[1]), \
            (pr.state, pr.detail)
        assert pr.p.poll() is None and calls[0] is None
        n = len(calls)
        clock.t += 10
        m.step()
        assert len(calls) == n                           # not at every step
        clock.t += 60
        m.step()
        assert len(calls) == n + 1 and calls[-1] == pr.p.pid and pr.state == "running"
        assert not [e for e in m.events if "port" in e["text"]]
    finally:
        _stop(pr)


def test_a_listener_of_this_account_beside_our_new_rojo_stops_ours(cfg, monkeypatch):
    """Our rojo started (the port looked free on 127.0.0.1), but another process listens on
    it: ours is stopped and said; at the next try the one there is adopted as before (this
    account's own Rojo started outside the client: a workstation's default, unchanged)."""
    m, pr, port, clock = _rojo_manager(cfg, monkeypatch, script="import time; time.sleep(120)")
    m.start("rojo")
    try:
        assert pr.p is not None
        child = pr.p
        me = socket.socket()
        me.bind(("127.0.0.1", port))
        me.listen(64)                           # the health checks' connections wait there
        try:
            m.step()
            assert _wait(lambda: child.poll() is not None)          # ours was ended
            assert pr.p is None and pr.state == "error"
            assert pr.detail.startswith(f"Rojo stopped: port {port} is also listened on by "
                                        f"pid {os.getpid()} (") and "not by the Rojo this client" \
                in pr.detail, pr.detail
            log = (m.log_dir / "rojo.log").read_text(encoding="utf-8")
            assert pr.detail in log
            assert any(e["text"] == pr.detail for e in m.events)
            clock.t += 31
            m.step()
            assert pr.adopted and pr.state == "running" and "started outside the client" in pr.detail
        finally:
            me.close()
    finally:
        _stop(pr)


def test_another_accounts_listener_is_never_adopted_and_ours_never_starts(cfg, monkeypatch):
    m, pr, port, clock = _rojo_manager(cfg, monkeypatch)
    other = FakePs([_Conn(4444, port)], {10: ME, 4444: {"name": "rojo.exe", "user": "SLOT\\old"}})
    pr.spec.port_guard = lambda own=None: REAL_CHECK(port, own, ps=other)
    pr.spec.health = lambda: (True, "a Rojo answers")    # it even answers like a Rojo
    m.start("rojo")
    m.step()
    for _ in range(3):
        clock.t += 31
        m.step()
    assert pr.p is None and not pr.adopted and pr.state == "error"
    want = (f"Rojo not started: port {port} is also listened on by pid 4444 (rojo.exe) of the "
            "account SLOT\\old, which is not this client's Rojo; end that process (or free the "
            "port) and the client starts it again")
    assert pr.detail == want and m.status("rojo")["detail"] == want
    assert [e["text"] for e in m.events if "4444" in e["text"]] == [want]        # said once
    assert (m.log_dir / "rojo.log").read_text(encoding="utf-8").count(want) == 1
    # the port is free again: Rojo starts
    other.conns = []
    pr.spec.health = lambda: (_listening(port), f"port {port}")
    clock.t += 31
    try:
        m.step()
        assert pr.p is not None and pr.state == "starting"
    finally:
        _stop(pr)


def test_another_accounts_listener_after_our_start_stops_ours(cfg, monkeypatch):
    m, pr, port, clock = _rojo_manager(cfg, monkeypatch, script="import time; time.sleep(120)")
    ps = FakePs([], {10: ME, 4444: {"name": "squat.exe", "user": None}})
    pr.spec.port_guard = lambda own=None: REAL_CHECK(port, own, ps=ps)
    m.start("rojo")
    try:
        child = pr.p
        assert child is not None
        ps.conns = [_Conn(4444, port)]                   # e.g. on [::1] beside our 127.0.0.1
        ps.procs[child.pid] = ME
        m.step()
        assert _wait(lambda: child.poll() is not None) and pr.state == "error"
        assert pr.detail.startswith(f"Rojo stopped: port {port} is also listened on by pid 4444 "
                                    "(squat.exe) of another account")
    finally:
        _stop(pr)


def test_without_psutil_rojo_starts_with_one_warning(cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    m, pr, port, clock = _rojo_manager(cfg, monkeypatch)
    m.start("rojo")
    try:
        assert pr.p is not None and pr.state == "starting"
        assert _wait(lambda: (m.step(), pr.state == "running")[1]) and pr.guard_at
        assert pr.p.poll() is None
        warn = [e["text"] for e in m.events if "not checked" in e["text"]]
        assert warn == [f"Rojo: the owner of port {port} was not checked: psutil is not "
                        f"installed, so who listens on Rojo's port {port} is not checked"]
    finally:
        _stop(pr)


def test_a_port_check_that_raises_is_a_warning_not_a_stop(cfg, monkeypatch):
    def boom(own=None):
        raise RuntimeError("x")
    m, pr, port, clock = _rojo_manager(cfg, monkeypatch, guard=boom)
    m.start("rojo")
    try:
        assert _wait(lambda: (m.step(), pr.state == "running")[1]) and pr.guard_at
        assert any("the port check failed (RuntimeError: x)" in e["text"] for e in m.events)
    finally:
        _stop(pr)
