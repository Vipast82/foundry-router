"""v0.181.352 (D64, Victor 2026-12-17: "One list for the account"): the Studio MCP relay lets
through one tool list for the lanes account (the gate's tools and the lanes'), and an agent's
session asks for the lanes' tighter list (context only). Everything runs for real on this
machine: the relay, the gate's MCP client and the connector, with a stand-in MCP server that
records every line it gets (the relay's commands are fixed; tests pass their own)."""

from __future__ import annotations

import ast
import json
import os
import re
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from foundry_client import mcp_relay as R
from tests.client.test_mcp_relay_v344 import ROOT, WRITE_PID, _connector, _hello

FAKE = r'''
import json, os, sys
''' + WRITE_PID + r'''
write_pid(sys.argv[1])
seen = open(sys.argv[3], "a", encoding="utf-8")
TOOLS = ["execute_luau", "capture_screenshot", "set_device_simulator", "upload_asset",
         "export_rbxm", "open_cloud_invoke", "get_studio_state"]
def say(m):
    sys.stdout.write(json.dumps(m) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    seen.write(line if line.endswith("\n") else line + "\n")
    seen.flush()
    m = json.loads(line)
    if "id" not in m or "method" not in m:
        continue
    if m["method"] == "initialize":
        r = {"protocolVersion": "2025-06-18",
             "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
             "instructions": "Use grep_scripts and capture_video.",
             "serverInfo": {"name": "fake-studio", "version": "1"}}
    elif m["method"] == "tools/list":
        page = (m.get("params") or {}).get("cursor")
        r = ({"tools": [{"name": t, "inputSchema": {"type": "object"}} for t in TOOLS[:4]],
              "nextCursor": "p2"} if page is None else
             {"tools": [{"name": t, "inputSchema": {"type": "object"}} for t in TOOLS[4:]]})
    elif m["method"] == "tools/call":
        code = (m["params"].get("arguments") or {}).get("code")
        if code == "ask":       # the server's own request and a notification first
            say({"jsonrpc": "2.0", "id": "s1", "method": "roots/list"})
            say({"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "hi"}})
        text = ("x" * 3000000) if code == "big" else ("ran " + m["params"]["name"])
        r = {"content": [{"type": "text", "text": text}]}
    else:
        r = {"echo": m["method"]}
    say({"jsonrpc": "2.0", "id": m["id"], "result": r})
'''

COMMUNITY = ["execute_luau", "capture_screenshot", "set_device_simulator"]  # the stand-in's, allowed


@pytest.fixture()
def world(tmp_path):
    fake = tmp_path / "fake_mcp.py"
    fake.write_text(FAKE, encoding="utf-8")
    seen = tmp_path / "seen.jsonl"
    seen.write_text("", encoding="utf-8")
    game = tmp_path / "studio-slot" / "work" / "Crash"
    game.mkdir(parents=True)
    (tmp_path / "studio-slot" / "slot.env").write_text("SLOT_GAME=Crash\n", encoding="utf-8")

    def server(**kw):
        cmds = {k: [sys.executable, str(fake), str(tmp_path / f"{k}.pid"), k, str(seen)]
                for k in R.KINDS}
        logs = []
        kw.setdefault("game_dir", lambda: R.game_dir_from(
            str(tmp_path / "studio-slot" / "slot.env")))
        s = R.RelayServer(tmp_path / "relay" / "mcp-relay.json", commands=cmds,
                          log=logs.append, **kw).start()
        s.logs = logs
        return s

    def lines():
        return [json.loads(x) for x in seen.read_text(encoding="utf-8").splitlines() if x]

    def calls():
        return [m["params"]["name"] for m in lines()
                if isinstance(m, dict) and m.get("method") == "tools/call"]
    return SimpleNamespace(server=server, calls=calls, lines=lines, seen=seen, game=game,
                           tmp=tmp_path)


def _client(monkeypatch, srv, kind="community", profile=""):
    from foundry_coordinator import mcp_stdio as M
    argv = _connector(srv.file, kind) + (["--profile", profile] if profile else [])
    monkeypatch.setenv("FOUNDRY_MCP_" + ("OFFICIAL" if kind == "official" else "COMMUNITY"),
                       json.dumps(argv))
    monkeypatch.setenv("PYTHONPATH", ROOT)
    return M.connect(kind, init_timeout=60)


def _raw_session(srv, profile=""):
    hello = {"v": 1, "token": srv.token, "server": "community"}
    if profile:
        hello["profile"] = profile
    s = socket.create_connection(("127.0.0.1", srv.port), timeout=30)
    s.sendall((json.dumps(hello) + "\n").encode())
    f = s.makefile("rb")
    assert json.loads(f.readline())["ok"] is True
    return s, f


def _send(s, m):
    s.sendall((m if isinstance(m, str) else json.dumps(m)).encode() + b"\n")


def _call(mid, name, args=None):
    return {"jsonrpc": "2.0", "id": mid, "method": "tools/call",
            "params": {"name": name, "arguments": {} if args is None else args}}


# ------------------------------------------------------------------ the lists

def test_the_account_list_and_the_lanes_tighter_one():
    com, off = R.allowed_tools("community"), R.allowed_tools("official")
    for t in ("execute_luau", "solo_playtest", "multiplayer_playtest", "eval_server_runtime",
              "eval_client_runtime", "get_runtime_logs", "capture_screenshot",
              "get_connected_instances", "get_request_status", "set_device_simulator"):
        assert t in com, t
    for t in ("execute_luau", "get_studio_state", "get_console_output", "list_roblox_studios",
              "start_stop_play"):
        assert t in off, t
    # nothing listed that no caller needs (D64: "only tools that the agent needs")
    assert len(com) == 10 and len(off) == 5
    for t in ("upload_asset", "manage_experience", "manage_monetization", "export_rbxm",
              "import_rbxm", "capture_video", "set_script_source", "insert_asset",
              "generate_model", "simulate_keyboard_input", "get_place_info", "grep_scripts"):
        assert t not in com, t
    for t in ("open_cloud_invoke", "upload_image", "save_place", "http_get", "store_image",
              "video_capture", "generate_mesh", "user_mouse_input", "multi_edit", "screen_capture"):
        assert t not in off, t
    # the lanes' list: never another tool; the official server's copy of execute_luau left out
    assert R.allowed_tools("community", "lane") == com
    assert R.allowed_tools("official", "lane") == off - {"execute_luau"}
    with pytest.raises(ValueError, match="unknown profile 'gate'"):
        R.allowed_tools("community", "gate")


def _called_tools(path):
    """Tool names the gate's code passes to call_tool / .call / call (string literals)."""
    tree = ast.parse(open(os.path.join(ROOT, path), encoding="utf-8").read())
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) in (
                "call_tool", "call", "_call", "tool") and n.args \
                and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str) \
                and re.fullmatch(r"[a-z]+_[a-z_]+", n.args[0].value):
            out.add(n.args[0].value)
    return out


def test_every_tool_the_gate_calls_is_on_the_account_list():
    allowed = R.allowed_tools("community") | R.allowed_tools("official")
    called = set()
    for p in ("foundry_coordinator/projects/roblox/studio_gate.py",
              "foundry_coordinator/mcp_stdio.py", "foundry_coordinator/studio_calls.py"):
        called |= _called_tools(p)
    assert {"execute_luau", "capture_screenshot", "get_studio_state"} <= called
    assert called <= allowed, sorted(called - allowed)
    # the gate's doctor checks these names in the tool list
    src = open(os.path.join(ROOT, "foundry_coordinator/projects/roblox/studio_gate.py"),
               encoding="utf-8").read()
    for name in re.findall(r'need\("doctor\.\w+_mcp", "(\w+)" in names', src):
        assert name in allowed, name


def test_the_game_copy_comes_from_the_slots_slot_env(tmp_path):
    env = tmp_path / "slot.env"
    env.write_text("SLOT_PROJECT=crash\nSLOT_GAME='Crash'\n", encoding="utf-8")
    assert R.game_dir_from(str(env)) == str(tmp_path / "work" / "Crash")
    for bad in ("SLOT_GAME=../x\n", "SLOT_GAME=\n", "SLOT_GAME=a b\n", ""):
        env.write_text(bad, encoding="utf-8")
        assert R.game_dir_from(str(env)) == ""
    assert R.game_dir_from(str(tmp_path / "none.env")) == ""


def test_a_path_is_checked_as_text_before_the_disk_is_read(monkeypatch):
    """A UNC or device path never reaches the disk (that would open it as the Studio account)."""
    root = "C:/Foundry/studio-slot/work/Crash"
    touched = []
    monkeypatch.setattr(R.os, "lstat", lambda p: touched.append(p) or pytest.fail(p))
    monkeypatch.setattr(R.os.path, "realpath", lambda p: touched.append(p) or pytest.fail(p))
    for bad in ("\\\\10.0.0.5\\s\\x", "//10.0.0.5/s/x", "\\\\?\\C:\\Foundry\\studio-slot\\work\\Crash\\a",
                "\\\\.\\pipe\\x", "\\\\host@80\\x", "C:/Foundry/studio-slot/work/Crash/a.rbxm:s",
                "C:/Foundry/studio-slot/work/Crash/../../x", "C:/Foundry/studio-slot/work/Crash/a.",
                "C:/Foundry/studio-slot/work/Crash/a ", "C:/Foundry/studio-slot/work/CRASH~1/a",
                "C:/Foundry/studio-slot/work/Crash", "C:/Foundry/studio-slot/work/Crashed/a",
                "Crash/a", "", 5, None, "C:/Foundry/studio-slot/work/Crash/a\x00b",
                "C:/Foundry/studio-slot/wor\u212a/Crash/a"):          # a Kelvin sign
        assert R._inside(bad, root) is False, bad
    assert touched == []
    assert R._drive_path("c:\\Foundry\\\\studio-slot/work/Crash/") == "c:/Foundry/studio-slot/work/Crash"


def test_which_arguments_count_as_files():
    args = {"code": "x", "target": "server", "instance_paths": ["game.Workspace"],
            "parent_path": "game", "source": {"path": "p1", "url": "u1"}, "filePath": "p2",
            "imagePaths": ["p3"], "files": [{"name": "p4"}], "output": {"directory": "p5"},
            "target_path": "p6"}
    got = sorted(v for _, v in R._path_args(args))
    assert got == ["p1", "p2", "p3", "p4", "p5", "p6", "u1"]


# ------------------------------------------------------------------ through the relay

def test_the_gate_sees_and_calls_only_the_accounts_tools(world, monkeypatch):
    srv = world.server()
    try:
        with _client(monkeypatch, srv) as c:
            # both pages of the list, each filtered (the cursor kept)
            assert [t["name"] for t in c.list_tools()] == COMMUNITY
            r = c.call_tool("set_device_simulator", {"deviceId": "x"}, timeout=30)
            assert not r["is_error"] and r["text"] == "ran set_device_simulator"
            for bad in ("upload_asset", "open_cloud_invoke", "export_rbxm"):
                r = c.call_tool(bad, {}, timeout=30)
                assert r["is_error"] and "not allowed on this slot (D64" in r["text"], r
        assert world.calls() == ["set_device_simulator"]
        cursors = [(m.get("params") or {}).get("cursor") for m in world.lines()
                   if m.get("method") == "tools/list"]
        assert cursors == [None, "p2"]
        st = srv.status()
        assert st["tools_refused"] == 3 and st["tools_limited"] is True
        assert st["refused_tools"] == ["upload_asset", "open_cloud_invoke", "export_rbxm"]
        assert any("refused 'upload_asset' on the community server" in m for m in srv.logs)
        assert not any("deviceId" in m for m in srv.logs)        # arguments never logged
    finally:
        srv.stop()


def test_a_lane_session_asks_for_the_tighter_list(world, monkeypatch):
    srv = world.server()
    try:
        with _client(monkeypatch, srv, profile="lane") as c:
            assert [t["name"] for t in c.list_tools()] == COMMUNITY
            assert not c.call_tool("execute_luau", {"code": "1"}, timeout=30)["is_error"]
        with _client(monkeypatch, srv, kind="official", profile="lane") as c:
            assert [t["name"] for t in c.list_tools()] == ["get_studio_state"]
            r = c.call_tool("execute_luau", {"code": "1"}, timeout=30)
            assert r["is_error"] and "not allowed" in r["text"]
        assert world.calls() == ["execute_luau"]
    finally:
        srv.stop()


def test_initialize_offers_only_tools_and_names_the_list(world):
    srv = world.server()
    try:
        s, f = _raw_session(srv)
        _send(s, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        res = json.loads(f.readline())["result"]
        assert set(res["capabilities"]) == {"tools"}
        assert res["instructions"].startswith("Use grep_scripts and capture_video.\n\n")
        assert "lets through only these tools: capture_screenshot, " in res["instructions"]
        assert "treat a refusal as a tooling stop" in res["instructions"]
        # listing resources or prompts gets empty lists from the relay; their reads are refused
        _send(s, {"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
        assert json.loads(f.readline()) == {"jsonrpc": "2.0", "id": 1, "result": {"resources": []}}
        _send(s, {"jsonrpc": "2.0", "id": 2, "method": "prompts/list"})
        assert json.loads(f.readline())["result"] == {"prompts": []}
        for i, meth in enumerate(("resources/read", "prompts/get", "completion/complete",
                                  "tasks/get", "sampling/createMessage")):
            _send(s, {"jsonrpc": "2.0", "id": 10 + i, "method": meth, "params": {}})
            got = json.loads(f.readline())
            assert got["id"] == 10 + i and got["error"]["code"] == -32601, got
        _send(s, {"jsonrpc": "2.0", "id": 20, "method": "ping"})
        assert json.loads(f.readline()) == {"jsonrpc": "2.0", "id": 20, "result": {"echo": "ping"}}
        s.close()
        assert [m["method"] for m in world.lines()] == ["initialize", "ping"]
    finally:
        srv.stop()


def test_the_relay_forwards_what_it_parsed_and_refuses_what_parsers_may_read_another_way(world):
    srv = world.server()
    try:
        s, f = _raw_session(srv)
        # duplicate keys (a parser keeping the first would run the other tool)
        _send(s, '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"upload_asset",'
                 '"name":"execute_luau","arguments":{}}}')
        _send(s, '{"jsonrpc":"2.0","id":2,"method":"tools/call","method":"tools/list"}')
        _send(s, '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"execute_luau",'
                 '"arguments":{"x":NaN}}}')
        _send(s, "[" * 100000 + "]" * 100000)                 # nested too deep
        # ids the down filter could not match
        for bad in ('1.0', 'true', '9007199254740993', '{"a":1}'):
            _send(s, '{"jsonrpc":"2.0","id":' + bad + ',"method":"tools/list"}')
        # an escaped name is the name it decodes to
        _send(s, '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"upload\\u005fasset"}}')
        got = json.loads(f.readline())
        assert got["id"] == 4 and got["result"]["isError"] is True
        # the session still works, and the server got the parsed form, not the raw bytes
        _send(s, '{ "jsonrpc" : "2.0", "id" : 5, "method" : "tools/call", "params" : '
                 '{"name": "execute_luau", "arguments": {"code": "\\u0031"}}}')
        assert json.loads(f.readline())["id"] == 5
        s.close()
        raw = world.seen.read_text(encoding="utf-8").splitlines()
        assert raw == ['{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"execute_luau",'
                       '"arguments":{"code":"1"}}}']
        assert srv.status()["tools_refused"] == 9
        assert "other" not in srv.status()["refused_tools"]
        notes = [m for m in srv.logs if "Studio MCP relay" in m]
        assert len(notes) <= R.NOTES_PER_SESSION and any("not strict JSON" in m for m in notes)
    finally:
        srv.stop()


def test_a_session_survives_a_line_nested_too_deep_and_ends_cleanly(world):
    """A RecursionError used to kill the reader thread and leave the session counted."""
    srv = world.server()
    try:
        for _ in range(R.MAX_SESSIONS + 1):
            s, f = _raw_session(srv)
            _send(s, "[" * 200000)
            _send(s, _call(1, "execute_luau"))
            assert json.loads(f.readline())["result"]["content"][0]["text"] == "ran execute_luau"
            f.close()                                   # makefile() holds the socket open too
            s.close()
        end = time.monotonic() + 20
        while srv.status()["sessions"] and time.monotonic() < end:
            time.sleep(0.1)
        assert srv.status()["sessions"] == 0
    finally:
        srv.stop()


def test_batches_lines_that_are_not_json_and_tool_notifications_never_reach_the_server(world):
    srv = world.server()
    try:
        s, f = _raw_session(srv)
        _send(s, [_call(1, "execute_luau"), _call(2, "upload_asset")])
        got = [json.loads(f.readline()) for _ in range(2)]
        assert [g["id"] for g in got] == [1, 2] and all(g["result"]["isError"] for g in got)
        s.sendall(b'{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "upl\n')
        _send(s, {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "upload_asset"}})
        _send(s, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                  "params": {"name": "execute_luau", "arguments": "x"}})
        assert "not a JSON object" in json.loads(f.readline())["result"]["content"][0]["text"]
        _send(s, _call(5, "execute_luau"))
        assert json.loads(f.readline()) == {"jsonrpc": "2.0", "id": 5, "result": {
            "content": [{"type": "text", "text": "ran execute_luau"}]}}
        s.close()
        assert world.calls() == ["execute_luau"]
        assert any("not strict JSON" in m for m in srv.logs)
    finally:
        srv.stop()


def test_split_reads_a_last_line_without_newline_and_the_servers_own_messages(world):
    srv = world.server()
    try:
        s, f = _raw_session(srv)
        msg = json.dumps(_call(1, "execute_luau", {"code": "ask"})).encode() + b"\n"
        for i in range(0, len(msg), 7):                 # one message over many reads
            s.sendall(msg[i:i + 7])
            time.sleep(0.005)
        # the server's own request and notification come through untouched, then the answer
        assert json.loads(f.readline()) == {"jsonrpc": "2.0", "id": "s1", "method": "roots/list"}
        assert json.loads(f.readline())["method"] == "notifications/message"
        assert json.loads(f.readline())["id"] == 1
        # the caller's answer to the server's request goes up
        _send(s, {"jsonrpc": "2.0", "id": "s1", "result": {"roots": []}})
        # a large answer (3 MB) in one line
        _send(s, _call(2, "execute_luau", {"code": "big"}))
        big = json.loads(f.readline())
        assert big["id"] == 2 and len(big["result"]["content"][0]["text"]) == 3000000
        # a last line without a newline still reaches the server
        s.sendall(json.dumps(_call(3, "execute_luau")).encode())
        s.shutdown(socket.SHUT_WR)
        assert json.loads(f.readline())["id"] == 3
        s.close()
        ups = world.lines()
        assert {"jsonrpc": "2.0", "id": "s1", "result": {"roots": []}} in ups
        assert world.calls() == ["execute_luau"] * 3
    finally:
        srv.stop()


def test_a_message_over_the_limit_ends_the_session_and_says_so(world, monkeypatch):
    monkeypatch.setattr(R, "MAX_UP_LINE", 4096)
    srv = world.server()
    try:
        s, f = _raw_session(srv)
        s.sendall(b"x" * 20000)
        assert f.readline() == b""                      # the session ended
        s.close()
        end = time.monotonic() + 20
        while not any("longer than 4096 bytes" in m for m in srv.logs) \
                and time.monotonic() < end:
            time.sleep(0.1)
        assert any("a community session sent a message longer than 4096 bytes: the session "
                   "ended" in m for m in srv.logs)
    finally:
        srv.stop()


def test_an_unknown_profile_is_refused_at_the_first_line(world):
    srv = world.server()
    try:
        s, reply = _hello(srv.port, v=1, token=srv.token, server="community", profile="gate")
        s.close()
        assert reply["ok"] is False and "unknown profile 'gate'" in reply["error"]
        s, reply = _hello(srv.port, v=1, token=srv.token, server="community", profile=["lane"])
        s.close()
        assert reply["ok"] is False and "not a name" in reply["error"]
        assert world.calls() == []
    finally:
        srv.stop()


WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="a file argument is a drive path: "
                                  "off Windows every one is refused (the next test)")


def test_off_windows_every_file_argument_is_refused(tmp_path):
    """The relay runs on a Windows slot. Elsewhere a path is no drive path, so the check
    refuses it, inside the game copy too (it fails closed)."""
    root = tmp_path / "work" / "Crash"
    (root / "out").mkdir(parents=True)
    if sys.platform == "win32":
        assert R._inside(str(root / "out" / "a.rbxm"), str(root)) is True
    else:
        assert R._inside(str(root / "out" / "a.rbxm"), str(root)) is False
        assert "outside the slot's game copy" in R.call_refusal(
            "export_rbxm", {"output_path": str(root / "out" / "a.rbxm")}, frozenset({"export_rbxm"}),
            lambda: str(root))


@WINDOWS_ONLY
def test_file_arguments_only_inside_the_game_copy(world, tmp_path):
    """No listed tool takes a path today: a relay given a list with one (as a later change
    might) lets a path through only inside the slot's game copy, never through a link."""
    srv = world.server(tools={"community": ("export_rbxm",), "official": ()})
    inside = str(world.game / "out" / "a.rbxm")
    outside = str(tmp_path / "elsewhere.rbxm")
    link = world.game / "link"
    try:
        import _winapi
        _winapi.CreateJunction(str(tmp_path), str(link))
        have_link = True
    except (ImportError, OSError):
        try:
            os.symlink(str(tmp_path), str(link), target_is_directory=True)
            have_link = True
        except (OSError, NotImplementedError):
            have_link = False
    try:
        s, f = _raw_session(srv)

        def call(mid, args):
            _send(s, _call(mid, "export_rbxm", args))
            return json.loads(f.readline())["result"]
        assert call(1, {"instance_paths": ["game.Workspace"], "output_path": inside}) == {
            "content": [{"type": "text", "text": "ran export_rbxm"}]}
        for i, args in enumerate([{"output_path": outside}, {"output_path": "out/a.rbxm"},
                                  {"source": {"path": outside}}, {"filePath": outside},
                                  {"output_path": inside + "/../../../../elsewhere.rbxm"},
                                  {"output_path": 5}, {"source": {"url": "https://x/y.rbxm"}}]):
            r = call(10 + i, args)
            assert r["isError"] and "outside the slot's game copy" in r["content"][0]["text"], args
        if have_link:
            r = call(30, {"output_path": str(link / "x.rbxm")})
            assert r["isError"], r
        s.close()
        assert world.calls() == ["export_rbxm"]
    finally:
        srv.stop()
        if have_link:
            try:
                os.rmdir(str(link)) if not os.path.islink(str(link)) else os.unlink(str(link))
            except OSError:
                pass


def test_no_game_copy_named_refuses_every_file_argument(world):
    srv = world.server(tools={"community": ("export_rbxm",), "official": ()},
                       game_dir=lambda: "")
    try:
        s, f = _raw_session(srv)
        _send(s, _call(1, "export_rbxm", {"output_path": str(world.game / "a")}))
        assert json.loads(f.readline())["result"]["isError"] is True
        s.close()
        assert world.calls() == []
    finally:
        srv.stop()


def test_the_client_starts_its_relay_with_the_account_list(monkeypatch):
    """The client's own start (follow_setting -> _start) passes no tools: the default, TOOLS."""
    import inspect
    assert inspect.signature(R.RelayServer.__init__).parameters["tools"].default is R.TOOLS
    got = {}

    class Fake:
        def __init__(self, *a, **kw):
            got.update(kw)

        def start(self):
            return self
    monkeypatch.setattr(R, "RelayServer", Fake)
    assert R._start(type("M", (), {})(), {"studio": {"mcp_relay_file": "x.json"}}, lambda s: None)
    assert "tools" not in got and "game_dir" not in got


def test_the_relay_tools_line_for_the_slots_status():
    assert R.relay_tools_line({}) == "relay-tools: not limited (client older than v0.181.352)"
    assert R.relay_tools_line({"tools_limited": False}).startswith("relay-tools: not limited")
    assert R.relay_tools_line({"tools_limited": True, "tools_refused": 0,
                               "refused_tools": []}) == "relay-tools: limited, 0 refused"
    assert R.relay_tools_line({"tools_limited": True, "tools_refused": 2,
                               "refused_tools": ["a b\nscripts: v9", "upload_asset"]}) == \
        "relay-tools: limited, 2 refused (last: upload_asset)"


# ------------------------------------------------------------------ who asks for which list

def test_agents_ask_for_the_lane_list_and_the_gate_for_the_accounts():
    from foundry_coordinator import slots as SL
    from tests.coordinator.test_windows_hardening_v351 import _chk
    win = {"os": "windows", "studio": "native", "host": "slotadmin@10.0.0.7",
           "studio_gate": True, "lanes_user": "slotlanes"}
    s = {**SL.configured(SimpleNamespace(raw={"slots": {"w": win}}, id="p"))["w"], "id": "w",
         "lanes_check": _chk()}
    for name, block in SL.kilo_mcp_overrides(s).items():
        assert block["command"][-1].endswith(" --profile lane"), block
    lane = SL.lane_mcp_block(s, "robloxstudio-mcp")
    # an environment variable, not a flag: a slot checkout older than this release ignores it
    assert "--profile" not in lane["command"] and lane["environment"]["FOUNDRY_MCP_PROFILE"] == "lane"
    assert "--profile" not in SL.mcp_env(s)             # the gate's own connectors
    lin = SL.configured(SimpleNamespace(raw={"slots": {"l": {"container": "c"}}}, id="p"))["l"]
    for block in SL.kilo_mcp_overrides(lin).values():
        assert "--profile" not in block["command"]


def test_an_existing_kilo_config_gets_the_lane_profile(tmp_path):
    """A live track's kilo.jsonc written before this release is patched to the new command."""
    from foundry_coordinator import slots as SL
    from tests.coordinator.test_windows_hardening_v351 import _chk
    win = {"os": "windows", "studio": "native", "host": "slotadmin@10.0.0.7",
           "studio_gate": True, "lanes_user": "slotlanes"}
    s = {**SL.configured(SimpleNamespace(raw={"slots": {"w": win}}, id="p"))["w"], "id": "w",
         "lanes_check": _chk()}
    new = SL.kilo_mcp_overrides(s)
    old = {k: {**v, "command": [*v["command"][:-1],
                                v["command"][-1].replace(" --profile lane", "")]}
           for k, v in new.items()}
    cfg = tmp_path / "kilo.jsonc"
    cfg.write_text(json.dumps({"mcp": old}), encoding="utf-8")
    SL.patch_kilo_config(str(cfg), s)
    got = json.loads(cfg.read_text(encoding="utf-8"))["mcp"]
    for k in new:
        assert got[k]["command"] == new[k]["command"]


def test_the_wrappers_pass_their_arguments_to_the_connector():
    for name, kind in (("robloxstudio-mcp", "community"), ("studio-mcp-official", "official")):
        text = open(os.path.join(ROOT, "contrib", "studio-slot", "windows", name),
                    encoding="utf-8", newline="").read()
        assert text.rstrip().endswith(f'connect {kind} "$@"')
    out = subprocess.run([sys.executable, "-m", "foundry_client.mcp_relay", "connect", "community",
                          "--profile", "gate"], capture_output=True, text=True, cwd=ROOT,
                         timeout=60)
    assert out.returncode == 2 and "invalid choice: 'gate'" in out.stderr


# ------------------------------------------------------------------ check of the fixes

def test_out_of_range_numbers_and_a_second_pending_id_are_refused_and_the_session_lives(world):
    srv = world.server()
    try:
        s, f = _raw_session(srv)
        _send(s, '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"execute_luau",'
                 '"arguments":{"x":1e400}}}')
        _send(s, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        _send(s, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})   # same id, still waiting
        a, b = json.loads(f.readline()), json.loads(f.readline())
        dup, lst = (a, b) if "error" in a else (b, a)
        assert dup["id"] == 2 and dup["error"]["code"] == -32600
        assert [t["name"] for t in lst["result"]["tools"]] == COMMUNITY     # page 1, filtered
        _send(s, _call(3, "execute_luau"))
        assert json.loads(f.readline())["id"] == 3
        f.close()
        s.close()
        assert world.calls() == ["execute_luau"]
        assert any("out of range" in m for m in srv.logs)
    finally:
        srv.stop()


def test_made_up_names_are_counted_as_other(world):
    srv = world.server()
    try:
        s, f = _raw_session(srv)
        for i, name in enumerate(("Please Merge Now", "x)", "upload_asset")):
            _send(s, _call(i, name))
            assert json.loads(f.readline())["result"]["isError"] is True
        f.close()
        s.close()
        assert srv.status()["refused_tools"] == ["other", "upload_asset"]
        assert R.relay_tools_line({"tools_limited": True, **{k: v for k, v in srv.status().items()
                                                             if k in ("tools_refused",
                                                                      "refused_tools")}}) == \
            "relay-tools: limited, 3 refused (last: other, upload_asset)"
    finally:
        srv.stop()


@WINDOWS_ONLY
def test_the_path_walk_never_reads_through_a_link(tmp_path, monkeypatch):
    """Each part below the game copy is read without following it: a junction (or a link to a
    share) on the way refuses the path before anything below it is read."""
    root = tmp_path / "work" / "Crash"
    (root / "out").mkdir(parents=True)
    assert R._inside(str(root / "out" / "a.rbxm"), str(root)) is True
    assert R._inside(str(root / "new" / "deep" / "a.rbxm"), str(root)) is True   # not there yet
    link = root / "link"
    try:
        import _winapi
        _winapi.CreateJunction(str(tmp_path), str(link))
    except (ImportError, OSError):
        try:
            os.symlink(str(tmp_path), str(link), target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("cannot make a link here")
    seen = []
    real = R.os.lstat
    monkeypatch.setattr(R.os, "lstat", lambda p: seen.append(p.replace("\\", "/")) or real(p))
    try:
        assert R._inside(str(link / "x" / "a.rbxm"), str(root)) is False
        assert not any(p.endswith("/link/x") or p.endswith("/link/x/a.rbxm") for p in seen), seen
    finally:
        try:
            os.rmdir(str(link)) if not os.path.islink(str(link)) else os.unlink(str(link))
        except OSError:
            pass


def test_the_connector_takes_the_profile_from_the_environment(world, monkeypatch):
    """A lane's Kilo on the slot sets FOUNDRY_MCP_PROFILE (an older checkout ignores it)."""
    from foundry_coordinator import mcp_stdio as M
    srv = world.server()
    try:
        monkeypatch.setenv("FOUNDRY_MCP_OFFICIAL", json.dumps(_connector(srv.file, "official")))
        monkeypatch.setenv("PYTHONPATH", ROOT)
        monkeypatch.setenv("FOUNDRY_MCP_PROFILE", "lane")
        with M.connect("official", init_timeout=60) as c:
            assert [t["name"] for t in c.list_tools()] == ["get_studio_state"]
        monkeypatch.setenv("FOUNDRY_MCP_PROFILE", "gate")              # unknown: ignored
        with M.connect("official", init_timeout=60) as c:
            assert [t["name"] for t in c.list_tools()] == ["execute_luau", "get_studio_state"]
    finally:
        srv.stop()
