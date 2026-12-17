"""v0.181.344 (D58): the Studio MCP relay. On a Windows slot the Foundry Client runs Studio's MCP
servers in the Studio account's session and the gate and the sessions reach them through a
loopback socket. Everything here runs for real on this machine, with a small stand-in MCP
server in place of Studio's (the client's commands are fixed; tests pass their own)."""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from foundry_client import mcp_relay as R

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Every stand-in writes its pid to a temporary file in the same folder and renames it into
# place, so the pid file is never seen empty (open(path, "w") empties it first and fills it
# only at close: a stop() in between left it empty and int('') raised).
WRITE_PID = r'''
def write_pid(path):
    tmp = path + ".%d.tmp" % os.getpid()
    with open(tmp, "w") as f:
        f.write(str(os.getpid()))
    os.replace(tmp, path)
'''

FAKE = r'''
import json, os, sys
''' + WRITE_PID + r'''
write_pid(sys.argv[1])
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "initialize":
        r = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
             "serverInfo": {"name": "fake-studio", "version": "1"}}
    elif m["method"] == "tools/list":
        r = {"tools": [{"name": "execute_luau", "inputSchema": {"type": "object"}}]}
    elif m["method"] == "tools/call":
        r = {"content": [{"type": "text", "text": "ran " + json.dumps(m["params"]["arguments"])
                          + " as " + sys.argv[2]}]}
    else:
        r = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}) + "\n")
    sys.stdout.flush()
'''


@pytest.fixture()
def fake(tmp_path):
    p = tmp_path / "fake_mcp.py"
    p.write_text(FAKE, encoding="utf-8")
    return p


def _server(tmp_path, fake, **kw):
    cmds = {k: [sys.executable, str(fake), str(tmp_path / f"{k}.pid"), k] for k in R.KINDS}
    logs = []
    s = R.RelayServer(tmp_path / "relay" / "mcp-relay.json", commands=cmds,
                      log=logs.append, **kw).start()
    s.logs = logs
    return s


def _connector(file, kind="official"):
    return [sys.executable, "-m", "foundry_client.mcp_relay", "connect", kind, "--file", str(file)]


def _wait_pid(pidfile, wait=15.0) -> bool:
    """The stand-in server has written its pid (the file is there and not empty)."""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            if pidfile.read_text().strip():
                return True
        except OSError:
            pass
        time.sleep(0.1)
    return False


def _gone(pidfile, wait=15.0) -> bool:
    """The stand-in server's process has ended (its pid is no longer running)."""
    pid = int(pidfile.read_text())
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                 capture_output=True, text=True).stdout
            if str(pid) not in out:
                return True
        else:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
        time.sleep(0.3)
    return False


def _hello(port, **kw):
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall((json.dumps(kw) + "\n").encode())
    line = b""
    while b"\n" not in line:
        b = s.recv(256)
        if not b:
            break
        line += b
    return s, json.loads(line.split(b"\n")[0] or b"{}")


# ---- the gate's own MCP client through the relay -----------------------------------------
def test_the_gates_mcp_client_reaches_the_server_through_the_relay(tmp_path, fake, monkeypatch):
    from foundry_coordinator import mcp_stdio as M
    srv = _server(tmp_path, fake)
    try:
        info = json.loads(srv.file.read_text(encoding="utf-8"))
        assert info["port"] == srv.port and len(info["token"]) >= 32 and info["v"] == 1
        monkeypatch.setenv("FOUNDRY_MCP_OFFICIAL", json.dumps(_connector(srv.file)))
        monkeypatch.setenv("PYTHONPATH", ROOT)
        with M.connect("official", init_timeout=60) as c:
            assert [t["name"] for t in c.list_tools()] == ["execute_luau"]
            r = c.call_tool("execute_luau", {"code": "print(1)"}, timeout=30)
            assert not r["is_error"] and r["text"] == 'ran {"code": "print(1)"} as official'
            assert srv.status()["sessions"] == 1
        # the gate closed its end: the server's process is ended with the session
        assert _gone(tmp_path / "official.pid")
        end = time.monotonic() + 10
        while srv.status()["sessions"] and time.monotonic() < end:
            time.sleep(0.1)
        assert srv.status()["sessions"] == 0 and srv.status()["served"] == 1
    finally:
        srv.stop()


def _git_bash() -> bool:
    """bash that takes C:/ paths (Git bash on Windows, or any bash elsewhere); never WSL's."""
    if not shutil.which("bash"):
        return False
    if os.name != "nt":
        return True
    try:
        out = subprocess.run(["bash", "-c", "uname -s"], capture_output=True, text=True,
                             timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.startswith(("MINGW", "MSYS", "CYGWIN"))


@pytest.mark.skipif(not _git_bash(), reason="needs Git bash on Windows")
def test_the_slots_wrapper_reaches_the_community_server_through_the_relay(tmp_path, fake):
    """contrib/studio-slot/windows/robloxstudio-mcp, as a session's Kilo starts it over ssh."""
    from foundry_coordinator import mcp_stdio as M
    srv = _server(tmp_path, fake)
    wrapper = os.path.join(ROOT, "contrib", "studio-slot", "windows", "robloxstudio-mcp")
    env = {**os.environ, "FOUNDRY_DIR": ROOT, "FOUNDRY_PY": sys.executable.replace("\\", "/"),
           "FOUNDRY_MCP_RELAY_FILE": str(srv.file).replace("\\", "/")}
    try:
        with M.McpClient(["bash", wrapper.replace("\\", "/")], name="community", env=env,
                         init_timeout=60) as c:
            r = c.call_tool("execute_luau", {"code": "x"}, timeout=30)
            assert r["text"] == 'ran {"code": "x"} as community'
        assert _gone(tmp_path / "community.pid")
    finally:
        srv.stop()


def test_the_server_ending_ends_the_connector(tmp_path):
    srv = R.RelayServer(tmp_path / "r.json", commands={"official": [sys.executable, "-c", "pass"]},
                        log=lambda s: None).start()
    try:
        p = subprocess.run(_connector(srv.file), input=b"", capture_output=True, timeout=60,
                           cwd=ROOT)
        assert p.returncode == 0, p.stderr
    finally:
        srv.stop()


# ---- refusals ------------------------------------------------------------------------------
def test_a_wrong_token_is_refused_and_starts_nothing(tmp_path, fake):
    srv = _server(tmp_path, fake)
    try:
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"v": 1, "port": srv.port, "token": "x" * 43}), encoding="utf-8")
        p = subprocess.run(_connector(bad), input=b"", capture_output=True, timeout=60, cwd=ROOT)
        assert p.returncode == 2 and b"wrong token" in p.stderr
        assert not list(tmp_path.glob("official.pid*"))     # nor its temporary name
        assert srv.status()["refused"] == 1 and srv.status()["served"] == 0
    finally:
        srv.stop()


def test_no_relay_file_exits_2_and_names_the_switch(tmp_path):
    p = subprocess.run(_connector(tmp_path / "none.json"), input=b"", capture_output=True,
                       timeout=60, cwd=ROOT)
    assert p.returncode == 2 and b"studio.mcp_relay" in p.stderr


def test_unknown_servers_old_protocols_and_bad_lines_are_refused(tmp_path, fake):
    srv = _server(tmp_path, fake)
    try:
        s, r = _hello(srv.port, v=1, token=srv.token, server="cmd.exe /c whoami")
        assert r["ok"] is False and "unknown server" in r["error"]
        s.close()
        for v in (2, True, "1"):
            s, r = _hello(srv.port, v=v, token=srv.token, server="official")
            assert r["ok"] is False and "protocol" in r["error"]
            s.close()
        s = socket.create_connection(("127.0.0.1", srv.port), timeout=10)
        s.sendall(b"x" * (R.HANDSHAKE_MAX + 10))
        assert b"too long" in s.recv(4096)
        s.close()
        assert not list(tmp_path.glob("*.pid*")) and srv.status()["served"] == 0
    finally:
        srv.stop()


def test_sessions_past_the_limit_are_refused_until_one_ends(tmp_path, fake):
    srv = _server(tmp_path, fake, max_sessions=1)
    try:
        s1, r1 = _hello(srv.port, v=1, token=srv.token, server="official")
        assert r1["ok"] is True
        s2, r2 = _hello(srv.port, v=1, token=srv.token, server="community")
        assert r2["ok"] is False and "1 relay sessions are open" in r2["error"]
        s2.close()
        s1.close()
        end = time.monotonic() + 15
        while srv.status()["sessions"] and time.monotonic() < end:
            time.sleep(0.1)
        s3, r3 = _hello(srv.port, v=1, token=srv.token, server="community")
        assert r3["ok"] is True
        s3.close()
    finally:
        srv.stop()


def test_stop_ends_sessions_and_removes_only_its_own_file(tmp_path, fake):
    srv = _server(tmp_path, fake)
    s, r = _hello(srv.port, v=1, token=srv.token, server="official")
    assert r["ok"]
    assert _wait_pid(tmp_path / "official.pid", wait=15)
    srv.stop()
    assert _gone(tmp_path / "official.pid") and not srv.file.exists()
    s.close()
    # a file another client wrote since (another token) is left alone
    srv2 = _server(tmp_path, fake)
    srv2.file.write_text(json.dumps({"v": 1, "port": 1, "token": "other"}), encoding="utf-8")
    srv2.stop()
    assert srv2.file.exists()


QUIET = r'''
import os, sys, time
''' + WRITE_PID + r'''
write_pid(sys.argv[1])
sys.stdin.close()
while True:
    time.sleep(1)
'''


def test_a_server_that_ignores_the_callers_end_is_ended_after_a_grace(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "GRACE_S", 1.0)
    q = tmp_path / "quiet.py"
    q.write_text(QUIET, encoding="utf-8")
    srv = R.RelayServer(tmp_path / "r.json", commands={"official": [sys.executable, str(q),
                                                                     str(tmp_path / "q.pid")]},
                        log=lambda s: None).start()
    try:
        s, ok = _hello(srv.port, v=1, token=srv.token, server="official")
        assert ok["ok"]
        assert _wait_pid(tmp_path / "q.pid", wait=15)
        s.close()
        assert _gone(tmp_path / "q.pid")
        end = time.monotonic() + 15
        while srv.status()["sessions"] and time.monotonic() < end:
            time.sleep(0.1)
        assert srv.status()["sessions"] == 0
    finally:
        srv.stop()


def test_bytes_sent_with_the_first_line_reach_the_server(tmp_path, fake):
    srv = _server(tmp_path, fake)
    try:
        c = socket.create_connection(("127.0.0.1", srv.port), timeout=20)
        c.sendall((json.dumps({"v": 1, "token": srv.token, "server": "official"}) + "\n"
                   + json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}) + "\n").encode())
        got = b""
        while got.count(b"\n") < 2:
            b = c.recv(4096)
            if not b:
                break
            got += b
        lines = got.split(b"\n")
        assert json.loads(lines[0])["ok"] is True and json.loads(lines[1])["id"] == 7
        c.close()
    finally:
        srv.stop()


def test_a_slow_first_line_is_cut_off_and_too_many_are_refused(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(R, "HANDSHAKE_S", 3.0)
    monkeypatch.setattr(R, "MAX_HANDSHAKES", 2)
    srv = _server(tmp_path, fake)
    try:
        t0 = time.monotonic()
        a = socket.create_connection(("127.0.0.1", srv.port), timeout=10)
        b = socket.create_connection(("127.0.0.1", srv.port), timeout=10)
        a.sendall(b"{")
        time.sleep(0.3)
        c = socket.create_connection(("127.0.0.1", srv.port), timeout=10)
        assert c.recv(100) == b""                      # a third waiting first line: closed
        c.close()
        # bytes at 1 s and 2 s: a 3 s wait per read would refuse at about 5 s; the whole line
        # has 3 s (no byte is sent after the deadline, so no reset can lose the answer)
        for at in (1.0, 2.0):
            time.sleep(max(0.0, t0 + at - time.monotonic()))
            a.sendall(b" ")
        a.settimeout(10)
        got = a.recv(4096)
        assert b"bad first line" in got and time.monotonic() - t0 < 4.5
        a.close()
        b.close()
        assert srv.status()["served"] == 0
    finally:
        srv.stop()


GRANDCHILD = r'''
import subprocess, sys
# a child that keeps this server's output open, then the server exits at end of input
# (it writes its pid as write_pid does: a temporary file renamed into place)
subprocess.Popen([sys.executable, "-c", "import os, sys, time; p = sys.argv[1]; "
                  "t = p + '.%d.tmp' % os.getpid(); f = open(t, 'w'); "
                  "f.write(str(os.getpid())); f.close(); os.replace(t, p); time.sleep(300)",
                  sys.argv[1]], stdin=subprocess.DEVNULL)
sys.stdin.read()
'''


def test_a_child_that_outlives_its_server_is_ended_too(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "GRACE_S", 1.0)
    g = tmp_path / "g.py"
    g.write_text(GRANDCHILD, encoding="utf-8")
    srv = R.RelayServer(tmp_path / "r.json", commands={"official": [sys.executable, str(g),
                                                                     str(tmp_path / "c.pid")]},
                        log=lambda s: None).start()
    try:
        s, ok = _hello(srv.port, v=1, token=srv.token, server="official")
        assert ok["ok"]
        assert _wait_pid(tmp_path / "c.pid", wait=20)
        s.close()
        assert _gone(tmp_path / "c.pid", wait=20)
        end = time.monotonic() + 15
        while srv.status()["sessions"] and time.monotonic() < end:
            time.sleep(0.1)
        assert srv.status()["sessions"] == 0
    finally:
        srv.stop()


def test_a_stop_while_the_server_starts_ends_it_and_refuses_the_caller(tmp_path, fake, monkeypatch):
    srv = _server(tmp_path, fake)
    real, started = R.subprocess.Popen, []

    def popen(argv, **kw):
        p = real(argv, **kw)
        started.append(p)
        srv.stop()                                     # the client stops right then
        return p
    monkeypatch.setattr(R.subprocess, "Popen", popen)
    s, r = _hello(srv.port, v=1, token=srv.token, server="official")
    assert r == {"ok": False, "error": "the relay is stopping"}
    s.close()
    assert started and started[0].wait(timeout=15) is not None
    assert srv.status()["sessions"] == 0 and srv.status()["served"] == 0


def test_stop_while_a_session_starts_and_a_busy_port(tmp_path, fake):
    srv = _server(tmp_path, fake)
    srv.sessions[99] = None                           # a session between its count and its start
    srv.stop()
    assert not srv.file.exists()
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    try:
        with pytest.raises(OSError):
            R.RelayServer(tmp_path / "b.json", port=taken.getsockname()[1],
                          log=lambda s: None).start()
        assert not (tmp_path / "b.json").exists() and not list(tmp_path.glob(".mcp-relay-*"))
    finally:
        taken.close()


def test_a_file_that_cannot_be_made_private_is_never_written_and_said_once(tmp_path, monkeypatch):
    with pytest.raises(OSError, match="could not be made private"):
        R.RelayServer(tmp_path / "r.json", log=lambda s: None, locker=lambda p: "no").start()
    assert not list(tmp_path.iterdir())
    # a lasting failure whose text names the new private folder each time is said once
    real = R.RelayServer

    def failing(file, **kw):
        return real(file, locker=lambda p: f"icacls failed: {p}: Access is denied.", **kw)
    monkeypatch.setattr(R, "RelayServer", failing)
    events = []
    cfg = {"studio": {"mcp_relay": True, "mcp_relay_file": str(tmp_path / "r.json")}}
    m = SimpleNamespace(cfg=cfg, relay_stop=threading.Event(), _event=lambda n, t: events.append(t))
    for _ in range(3):
        assert R.follow_setting(m) == "failed"
    assert len(events) == 1 and "<new r.json>" in events[0] and ".mcp-relay-" not in events[0]
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name != "nt", reason="Windows permissions")
def test_on_windows_the_relay_file_is_readable_by_its_account_and_administrators_only(tmp_path, fake):
    srv = _server(tmp_path, fake)
    try:
        acl = subprocess.run(["icacls", str(srv.file)], capture_output=True, text=True).stdout
        assert "BUILTIN\\Administrators:(F)" in acl and "NT AUTHORITY\\SYSTEM:(F)" in acl
        assert "Users" not in acl.replace("BUILTIN\\Administrators", "") \
            and "Everyone" not in acl and "(I)" not in acl, acl
    finally:
        srv.stop()


def test_the_servers_commands_are_fixed_by_the_client():
    if os.name == "nt":
        assert R.server_argv("official")[0].lower().endswith("system32\\cmd.exe")
        assert R.server_argv("official")[1:3] == ["/d", "/c"]
        assert R.server_argv("official")[3].endswith(os.path.join("Roblox", "mcp.bat"))
    assert R.server_argv("community")[-2:] == ["-y", R.COMMUNITY_PACKAGE]
    with pytest.raises(ValueError):
        R.server_argv("anything")


# ---- the client's settings -------------------------------------------------------------------
@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    from foundry_client import config, secrets
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(secrets, "_kr", lambda: None)
    for k in ("KILO_SERVER_PASSWORD", "FOUNDRY_COORDINATOR_KEY"):
        monkeypatch.setenv(f"FOUNDRY_CLIENT_SECRET_{k}", "x")
    c = copy.deepcopy(config.DEFAULTS)
    (tmp_path / "game").mkdir()
    (tmp_path / "profiles").mkdir()
    c["client"]["state_dir"] = str(tmp_path / "state")
    c["workspace"].update(game=str(tmp_path / "game"), profiles=str(tmp_path / "profiles"))
    c["components"]["kilo"]["path"] = sys.executable
    c["components"]["supervisor"]["enabled"] = False
    return c


def test_the_relay_ships_off_and_a_bad_port_is_refused(cfg):
    from foundry_client import config
    assert config.DEFAULTS["studio"]["mcp_relay"] is False
    assert config.DEFAULTS["studio"]["mcp_relay_port"] == 0
    bad = copy.deepcopy(cfg)
    bad["studio"]["mcp_relay_port"] = 70000
    assert any("mcp_relay_port" in e for e in config.validate(bad))
    assert config.check_input({"studio": {"mcp_relay": "yes"}})


def test_saving_the_setting_starts_moves_and_stops_the_relay(cfg, tmp_path):
    """The settings page's Save (PUT /api/settings) inside a running client."""
    from fastapi.testclient import TestClient
    from foundry_client import api
    from foundry_client.manager import Manager
    m = Manager(cfg, popen=lambda argv, **k: SimpleNamespace(pid=1, poll=lambda: None))
    m.relay_stop = threading.Event()                 # what `foundry-client run` sets
    c = TestClient(api.create_app(m, "t" * 40), base_url="http://127.0.0.1")
    h = {"X-Client-Token": "t" * 40}
    f = tmp_path / "relay" / "r.json"
    try:
        r = c.put("/api/settings", headers=h, json={"settings": {"studio": {
            "mcp_relay": True, "mcp_relay_file": str(f)}}})
        assert r.status_code == 200, r.text
        assert m.mcp_relay is not None and json.loads(f.read_text())["port"] == m.mcp_relay.port
        st = c.get("/api/status", headers=h).json()["mcp_relay"]
        assert st["on"] is True and st["port"] == m.mcp_relay.port
        g = tmp_path / "relay" / "g.json"
        r = c.put("/api/settings", headers=h, json={"settings": {"studio": {"mcp_relay_file": str(g)}}})
        assert r.status_code == 200 and g.exists() and not f.exists()
        old = m.mcp_relay.port
        r = c.put("/api/settings", headers=h, json={"settings": {"studio": {"mcp_relay_port": 0}}})
        assert m.mcp_relay.port == old                        # unchanged: no restart
        r = c.put("/api/settings", headers=h, json={"settings": {"studio": {"mcp_relay": False}}})
        assert r.status_code == 200 and m.mcp_relay is None and not g.exists()
        assert c.get("/api/status", headers=h).json()["mcp_relay"] == {"on": False}
        r = c.put("/api/settings", headers=h, json={"settings": {"studio": {"mcp_relay_port": -1}}})
        assert r.status_code == 400
        # a port in use: the save is kept, the answer and the status say why, and it is tried
        # again (keep) once the port is free
        taken = socket.socket()
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        port = taken.getsockname()[1]
        r = c.put("/api/settings", headers=h, json={"settings": {"studio": {
            "mcp_relay": True, "mcp_relay_port": port}}})
        assert r.status_code == 200 and "did not start" in r.json()["note"]
        assert m.mcp_relay is None and r.json()["mcp_relay"]["error"]
        assert c.get("/api/status", headers=h).json()["mcp_relay"]["error"]
        taken.close()
        stop = threading.Event()
        R.keep(m, stop, every=0.2)
        end = time.monotonic() + 15
        while m.mcp_relay is None and time.monotonic() < end:
            time.sleep(0.1)
        stop.set()
        assert m.mcp_relay is not None and m.mcp_relay.port == port
        assert c.get("/api/status", headers=h).json()["mcp_relay"]["on"] is True
    finally:
        if getattr(m, "mcp_relay", None) is not None:
            m.mcp_relay.stop()


def test_a_retry_says_a_failure_once_follows_the_settings_now_and_stops_at_exit(cfg, tmp_path):
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    events = []
    cfg["studio"].update(mcp_relay=True, mcp_relay_port=taken.getsockname()[1],
                         mcp_relay_file=str(tmp_path / "r.json"))
    m = SimpleNamespace(cfg=cfg, relay_stop=threading.Event(),
                        _event=lambda n, t: events.append(t))
    try:
        for _ in range(4):
            assert R.follow_setting(m) == "failed"
        assert len([e for e in events if "did not start" in e]) == 1
        # the setting is turned off before a retry: the retry reads the settings as they are
        m.cfg = copy.deepcopy(cfg)
        m.cfg["studio"]["mcp_relay"] = False
        taken.close()
        assert R.follow_setting(m) == "unchanged" and m.mcp_relay is None
        m.cfg["studio"]["mcp_relay"] = True
        assert R.follow_setting(m) == "started" and (tmp_path / "r.json").exists()
        R.shutdown(m)
        assert m.mcp_relay is None and not (tmp_path / "r.json").exists()
        assert R.follow_setting(m) == "unchanged" and m.mcp_relay is None   # none after exit
    finally:
        taken.close()
        if getattr(m, "mcp_relay", None) is not None:
            m.mcp_relay.stop()


def test_a_manager_outside_the_run_loop_never_listens(cfg, tmp_path):
    cfg["studio"].update(mcp_relay=True, mcp_relay_file=str(tmp_path / "r.json"))
    m = SimpleNamespace(_event=lambda *a: None)
    assert R.follow_setting(m, cfg) == "not started"
    assert not (tmp_path / "r.json").exists()


def test_the_settings_page_has_the_three_controls():
    with open(os.path.join(ROOT, "foundry_client", "static", "client.html"), encoding="utf-8") as fh:
        html = fh.read()
    for k in ("studio.mcp_relay", "studio.mcp_relay_port", "studio.mcp_relay_file"):
        assert f'["{k}", ' in html
    assert "toast(r.note" in html                       # a relay that did not start is said


def test_both_sides_look_for_the_same_file_by_default(cfg):
    assert R.relay_file(cfg["studio"]) == R.default_file()
    if os.name == "nt":
        assert str(R.default_file()).replace("\\", "/") == R.SLOT_FILE
