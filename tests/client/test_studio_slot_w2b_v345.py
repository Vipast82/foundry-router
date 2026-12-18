"""v0.181.345 (D49 W2, second half): the Studio side of a Windows slot's gate.

The coordinator's commands reach a Windows slot over ssh as the upkeep account; Studio runs in
the Studio account's desktop session (D59). The Foundry Client there reopens Studio when the
gate asks through its Studio MCP relay (`python -m foundry_client.mcp_relay reopen`): forced
(Studio is ended when it asks to save, its auto-recovery copies removed) and on the place the
slot's router settings name. The relay file may also be read by one more account (the upkeep
account, studio.mcp_relay_reader). The slot's Git bash scripts (slot-checkout, studio-reopen)
run here for real under Git bash where this machine has it, against a temp mirror, with stand-ins
for the slot's python (never this workstation's own Foundry Client) and for Studio."""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from foundry_client import mcp_relay as R
from foundry_client import studio as ST

ROOT = Path(__file__).resolve().parents[2]
WIN_DIR = ROOT / "contrib" / "studio-slot" / "windows"
SID = "S-1-5-21-1111111111-2222222222-3333333333-1001"


# ------------------------------------------------------------------ a Studio stand-in

class FakeStudio:
    """WinBackend's calls: one Studio window that asks to save when closed (a slot always has
    unsaved changes after a push), ended only by kill; the launch opens the slot's place."""

    def __init__(self, title="[SLOT-3] Game - Roblox Studio", asks=True):
        self.title, self.asks = title, asks
        self.alive = {101: True}
        self.wins = [{"hwnd": 1, "pid": 101, "title": title}]
        self.calls = []

    def windows(self):
        return [w for w in self.wins if self.alive.get(w["pid"])]

    def pid_alive(self, pid):
        return bool(self.alive.get(pid))

    def close(self, hwnd):
        self.calls.append(("close", hwnd))
        if hwnd == 1 and self.asks:
            self.wins.append({"hwnd": 2, "pid": 101, "title": "Roblox Studio"})  # "Save?"
        elif hwnd == 1:
            self.alive[101] = False

    def kill(self, pid):
        self.calls.append(("kill", pid))
        self.alive[pid] = False

    def idle_seconds(self):
        return 9999.0

    def launch(self, uri):
        self.calls.append(("launch", uri))
        self.alive[202] = True
        self.wins.append({"hwnd": 3, "pid": 202, "title": self.title})


def _settings(**kw):
    st = dict(ST.DEFAULTS)
    st.update(auto_reopen=True, place_id=111, universe_id=222, title_match="[SLOT-",
              idle_minutes=0, max_per_hour=20)
    st.update(kw)
    return st


def _reopener(tmp_path, be, st=None, ar=None):
    now = [1_000_000.0]                     # the job's own clock: its waits pass at once

    def nap(s):
        now[0] += s
    r = ST.StudioReopen(lambda: st or _settings(), str(tmp_path / "state"),
                        backend_factory=lambda: be, sleep=nap, clock=lambda: now[0],
                        plugin_settings_dir=str(tmp_path / "plugins"))
    r.autorecovery_dirs = ar if ar is not None else [str(tmp_path / "autosaves")]
    return r


class Mgr:
    def __init__(self, studio=None):
        self.studio = studio


def _server(tmp_path, ops=None, **kw):
    return R.RelayServer(tmp_path / "relay" / "r.json", locker=lambda p, *a: "", log=lambda s: None,
                         ops=ops, **kw).start()


def _slot_env(tmp_path, text):
    p = tmp_path / "slot.env"
    p.write_text(text, encoding="utf-8")
    return str(p)


# ------------------------------------------------------------------ the reopen request

def test_a_reopen_through_the_relay_ends_studio_and_opens_the_slots_place(tmp_path):
    be = FakeStudio()
    ar = tmp_path / "autosaves"
    ar.mkdir()
    (ar / "Game_AutoRecovery_0.rbxl").write_bytes(b"x")
    (ar / "keep.rbxl").write_bytes(b"y")
    # v0.181.354 (D62, B-06): the place is the client's own settings; the request names the same
    reopen = _reopener(tmp_path, be, st=_settings(place_id=9001, universe_id=9002,
                                                  never_place_ids=[77]))
    srv = _server(tmp_path, ops={"reopen": R.reopen_op(Mgr(reopen), poll=0.01)})
    out = []
    try:
        env = _slot_env(tmp_path, "STUDIO_OPEN='roblox-studio:1+launchmode:edit+task:EditPlace"
                                  "+placeId:9001+universeId:9002'\nROJO_NEVER_PLACE_IDS='77 88'\n")
        rc = R.reopen(str(srv.file), env, task="T1", out=out.append, err=out.append)
    finally:
        srv.stop()
    assert rc == 0, out
    assert out[-1].startswith("studio-reopen: Studio is back (TEST place reopened")
    # the polite close asked to save: a slot's Studio is ended, not left open
    assert ("kill", 101) in be.calls
    launch = [c for c in be.calls if c[0] == "launch"]
    assert launch == [("launch", "roblox-studio:1+launchmode:edit+task:EditPlace+placeId:9001"
                                 "+universeId:9002")]
    job = list(reopen.jobs.values())[-1]
    assert job["force"] is True and job["task"] == "T1"
    assert "overrides" not in job          # v0.181.354: the job reads the client's own settings
    texts = " | ".join(s["text"] for s in job["steps"])
    assert "Studio asked 'Roblox Studio' (unsaved changes)" in texts and "Studio ended" in texts
    assert "removed 1 auto-recovery copy" in texts
    assert not (ar / "Game_AutoRecovery_0.rbxl").exists() and (ar / "keep.rbxl").exists()
    assert srv.status()["requests"] == 1


def test_a_workstation_reopen_still_cancels_the_save_question(tmp_path):
    be = FakeStudio()
    reopen = _reopener(tmp_path, be)
    job = reopen.start(task="ws", wait=True)
    assert job["state"] == "failed" and "cancelled, Studio left open" in job["result"]
    assert ("kill", 101) not in be.calls and be.alive[101]


def test_a_failed_reopen_answers_why_and_the_place_falls_back_to_the_clients_own(tmp_path):
    be = FakeStudio(title="Some other place - Roblox Studio")
    reopen = _reopener(tmp_path, be)
    srv = _server(tmp_path, ops={"reopen": R.reopen_op(Mgr(reopen), poll=0.01)})
    out = []
    try:
        rc = R.reopen(str(srv.file), str(tmp_path / "none.env"), out=out.append, err=out.append)
    finally:
        srv.stop()
    assert rc == 1 and out[-1].startswith("studio-reopen: Studio was not reopened: the TEST "
                                          "window did not appear"), out
    assert ("launch", ST.launch_uri(_settings())) in be.calls       # the client's own place


def test_the_reopen_request_is_refused_without_a_reopen_or_a_token(tmp_path):
    out = []
    srv = _server(tmp_path)                                          # a client with no ops
    try:
        assert R.reopen(str(srv.file), "", out=out.append, err=out.append) == 2
        assert "this client takes no requests" in out[-1]
    finally:
        srv.stop()
    srv = _server(tmp_path, ops={"reopen": R.reopen_op(Mgr(None))})
    try:
        assert R.reopen(str(srv.file), "", out=out.append, err=out.append) == 1
        assert out[-1] == "studio-reopen: Studio was not reopened: this client has no Studio reopen"
        info = json.loads(srv.file.read_text(encoding="utf-8"))
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({**info, "token": "nope"}), encoding="utf-8")
        assert R.reopen(str(bad), "", out=out.append, err=out.append) == 2
        assert "wrong token" in out[-1]
        # an op that is not known, and one that is not text
        for op in ("format", 7, None):
            s = socket.create_connection(("127.0.0.1", info["port"]), timeout=5)
            s.sendall((json.dumps({"v": 1, "token": info["token"], "op": op}) + "\n").encode())
            line = s.makefile("rb").readline()
            s.close()
            assert json.loads(line)["ok"] is False and "unknown request" in json.loads(line)["error"]
        assert R.reopen(str(tmp_path / "missing.json"), "", out=out.append, err=out.append) == 2
    finally:
        srv.stop()


def test_at_most_two_requests_run_at_once(tmp_path):
    gate, started = threading.Event(), []

    def slow(hello, gone=None):
        started.append(1)
        gate.wait(10)
        return {"ok": True, "state": "done", "result": "ok"}
    srv = _server(tmp_path, ops={"reopen": slow})
    outs = [[], [], []]
    try:
        th = [threading.Thread(target=R.reopen, args=(str(srv.file), ""),
                               kwargs={"out": outs[i].append, "err": outs[i].append})
              for i in range(2)]
        for t in th:
            t.start()
        t0 = time.monotonic()
        while len(started) < 2 and time.monotonic() - t0 < 10:
            time.sleep(0.02)
        assert R.reopen(str(srv.file), "", out=outs[2].append, err=outs[2].append) == 2
        assert "2 requests are running" in outs[2][-1]
        gate.set()
        for t in th:
            t.join(10)
        assert all(o and o[-1].startswith("studio-reopen: Studio is back") for o in outs[:2])
    finally:
        gate.set()
        srv.stop()


def test_a_forced_reopen_never_answers_from_one_already_done(tmp_path):
    be = FakeStudio(asks=False)
    reopen = _reopener(tmp_path, be)
    first = reopen.start(task="a", wait=True)
    assert first["state"] == "done"
    again = reopen.start(task="b", wait=True)                       # a workstation request
    assert again["job"] == first["job"]                             # joins the one just done
    forced = reopen.start(task="c", wait=True, force=True)          # the gate may have moved Rojo
    assert forced["job"] != first["job"] and forced["state"] == "done"


def test_a_request_never_opens_a_place_the_client_never_opens(tmp_path):
    """The request's never list adds to the client's own (LIVE), never replaces it.
    v0.181.354 (D62, B-06): an override naming another place than the client's own is refused
    by the job itself, whatever its never list says."""
    be = FakeStudio(asks=False)
    reopen = _reopener(tmp_path, be, st=_settings(never_place_ids=[777]))
    for ov in ({"place_id": 777, "universe_id": 222, "never_place_ids": []},
               {"place_id": 778, "universe_id": 222, "never_place_ids": [5]},
               {"place_id": 111, "universe_id": 9}):
        job = reopen.start(task="g", wait=True, force=True, overrides=ov)
        assert job["state"] == "failed" and "not this client's own" in job["result"], job
    assert not [c for c in be.calls if c[0] == "launch"]
    # the request's list adds: its own place listed there is refused
    job = reopen.start(task="g", wait=True, force=True,
                       overrides={"place_id": 111, "never_place_ids": [111]})
    assert job["state"] == "failed" and "never_place_ids" in job["result"], job
    job = reopen.start(task="g", wait=True, force=True,
                       overrides={"place_id": 111, "universe_id": 222, "never_place_ids": [5]})
    assert job["state"] == "done" and ("launch", ST.launch_uri(_settings())) in be.calls
    # a client whose own list is not a list fails closed (it never opens a place unchecked)
    bad = _reopener(tmp_path, FakeStudio(asks=False), st=_settings(never_place_ids="777"))
    job = bad.start(task="g", wait=True, force=True)
    assert job["state"] == "failed" and "never_place_ids" in job["result"]


def test_a_forced_reopen_joins_only_a_forced_one_for_the_same_place(tmp_path):
    reopen = _reopener(tmp_path, FakeStudio(asks=False))
    ov = {"place_id": 5, "universe_id": 6}
    reopen.jobs["sr-ws"] = {"job": "sr-ws", "task": "workstation", "dry_run": False,
                            "state": "running", "steps": [], "result": "", "started": 0}
    busy = reopen.start(task="g", force=True, overrides=ov)
    assert busy["state"] == "failed" and "another Studio reopen is running (job sr-ws" in \
        busy["result"]
    reopen.jobs["sr-ws"]["state"] = "done"
    reopen.jobs["sr-g1"] = {"job": "sr-g1", "task": "g1", "dry_run": False, "state": "running",
                            "steps": [], "result": "", "started": 0, "force": True,
                            "overrides": ov}
    assert reopen.start(task="g2", force=True, overrides=ov)["job"] == "sr-g1"     # joined
    other = reopen.start(task="g3", force=True, overrides={"place_id": 8, "universe_id": 6})
    assert other["state"] == "failed" and "job sr-g1" in other["result"]
    assert reopen.start(task="ws")["job"] == "sr-g1"   # a workstation request joins as before


def test_a_caller_that_left_frees_its_request_and_an_error_is_a_failure(tmp_path):
    seen = []

    def wait_for_gone(hello, gone):
        t0 = time.monotonic()
        while not gone() and time.monotonic() - t0 < 10:
            time.sleep(0.02)
        seen.append(gone())
        return {"ok": False, "state": "running"}
    srv = _server(tmp_path, ops={"reopen": wait_for_gone})
    try:
        info = json.loads(srv.file.read_text(encoding="utf-8"))
        s = socket.create_connection(("127.0.0.1", info["port"]), timeout=5)
        # bytes after the request line do not hide that the caller has gone
        s.sendall((json.dumps({"v": 1, "token": info["token"], "op": "reopen"}) + "\nextra")
                  .encode())
        t0 = time.monotonic()
        while srv.ops_running == 0 and time.monotonic() - t0 < 5:
            time.sleep(0.02)
        assert srv.ops_running == 1
        s.close()                                        # the gate's ssh session ended
        t0 = time.monotonic()
        while srv.ops_running and time.monotonic() - t0 < 10:
            time.sleep(0.02)
        assert srv.ops_running == 0 and seen == [True]
    finally:
        srv.stop()
    # the reopen op itself stops waiting (the job goes on)
    reopen = _reopener(tmp_path, FakeStudio(asks=False))
    reopen.jobs["sr-x"] = {"job": "sr-x", "task": "x", "dry_run": False, "state": "running",
                           "steps": [], "result": "", "started": 0, "force": True,
                           "overrides": {}}
    out = R.reopen_op(Mgr(reopen), poll=0.01)({}, lambda: True)
    assert out["state"] == "running" and "the caller left" in out["error"]

    def broken(hello, gone):
        raise RuntimeError("boom")
    srv = _server(tmp_path, ops={"reopen": broken})
    out = []
    try:
        assert R.reopen(str(srv.file), "", out=out.append, err=out.append) == 1
        assert out[-1] == "studio-reopen: Studio was not reopened: RuntimeError: boom"
    finally:
        srv.stop()


def test_the_place_the_gate_sends_is_cleaned():
    assert ST.clean_overrides({"place_id": 5, "universe_id": 6, "never_place_ids": [1, 2],
                               "title_match": "x"}) == {"place_id": 5, "universe_id": 6,
                                                        "never_place_ids": [1, 2]}
    for bad in ({"place_id": True}, {"place_id": "5"}, {"place_id": -1}, {"place_id": 2 ** 60},
                {"never_place_ids": [1, "2"]}, {"never_place_ids": list(range(1, 60))}, None, 7):
        assert ST.clean_overrides(bad) == {}, bad


def test_the_slots_router_settings_are_read_from_slot_env(tmp_path):
    p = _slot_env(tmp_path, "X=1\nSTUDIO_OPEN='roblox-studio:1+launchmode:edit+task:EditPlace+"
                            "placeId:12+universeId:34'\r\nROJO_NEVER_PLACE_IDS='5 x 6'\n")
    assert R.read_slot_env(p) == {"place_id": 12, "universe_id": 34, "never": [5, 6]}
    assert R.read_slot_env(_slot_env(tmp_path, "STUDIO_OPEN='roblox-studio:1+placeId:0'\n")) == {}
    assert R.read_slot_env(str(tmp_path / "missing")) == {}
    assert R.default_slot_env().replace("\\", "/").endswith("/.config/foundry-slot/slot.env")


# ------------------------------------------------------------------ the reader

def test_the_relay_file_is_locked_for_the_reader_too(tmp_path):
    seen = []
    srv = R.RelayServer(tmp_path / "r.json", log=lambda s: None, reader=SID,
                        locker=lambda p, *a: seen.append((Path(p).name, a)) or "").start()
    try:
        assert seen[0][1] == () and seen[1] == ("r.json", (SID,))   # the folder, then the file
    finally:
        srv.stop()
    assert "not an account SID" in R.lock_file(tmp_path, reader="S-1-5-32-544") or os.name != "nt"


def _acl(path) -> dict:
    """{SID: rights} of a file's permissions, read with PowerShell (names are localized)."""
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          f"(Get-Acl -LiteralPath '{path}').Access | ForEach-Object {{ "
                          "$_.IdentityReference.Translate([Security.Principal.SecurityIdentifier])"
                          ".Value + '=' + $_.FileSystemRights + '=' + $_.IsInherited }"],
                         capture_output=True, text=True, timeout=60).stdout
    return {ln.split("=")[0]: ln.split("=", 1)[1] for ln in out.splitlines() if "=" in ln}


@pytest.mark.skipif(os.name != "nt", reason="Windows permissions")
def test_on_windows_the_reader_may_read_the_relay_file_and_nothing_else(tmp_path):
    me = R._own_sid()
    if not me.startswith("S-1-5-21-"):
        pytest.skip("not an account SID")
    guest = me.rsplit("-", 1)[0] + "-501"     # this machine's built-in Guest: another account
    srv = R.RelayServer(tmp_path / "relay" / "r.json", log=lambda s: None, reader=guest).start()
    try:
        acl = _acl(srv.file)
    finally:
        srv.stop()
    assert acl.get(guest, "").startswith("Read") and acl[guest].endswith("=False"), acl
    assert acl[me].startswith("FullControl") and not any(v.endswith("=True") for v in acl.values())
    assert set(acl) <= {me, guest, "S-1-5-32-544", "S-1-5-18"}, acl


def test_the_reader_setting_is_checked_and_on_the_settings_page():
    assert ST.validate({**_settings(), "mcp_relay_reader": SID}) == []
    assert ST.validate({**_settings(), "mcp_relay_reader": ""}) == []
    for bad in ("S-1-5-32-544", "Everyone", 5):
        assert any("mcp_relay_reader" in e for e in ST.validate({**_settings(),
                                                                 "mcp_relay_reader": bad})), bad
    from foundry_client import config
    assert config.DEFAULTS["studio"]["mcp_relay_reader"] == ""
    page = (ROOT / "foundry_client" / "static" / "client.html").read_text(encoding="utf-8")
    assert '["studio.mcp_relay_reader", ' in page


def test_a_reader_change_restarts_the_relay(tmp_path, monkeypatch):
    starts = []

    class Fake:
        def __init__(self, file, port=0, log=None, ops=None, reader=""):
            self.file, self.port_wanted, self.reader = Path(file), port, reader
            starts.append(reader)

        def start(self):
            return self

        def stop(self):
            pass
    monkeypatch.setattr(R, "RelayServer", Fake)

    class M:
        relay_stop = threading.Event()
    m = M()
    st = {"mcp_relay": True, "mcp_relay_file": str(tmp_path / "r.json")}
    assert R.follow_setting(m, {"studio": st}, log=lambda s: None) == "started"
    assert R.follow_setting(m, {"studio": st}, log=lambda s: None) == "unchanged"
    assert R.follow_setting(m, {"studio": {**st, "mcp_relay_reader": SID}},
                            log=lambda s: None) == "restarted"
    assert starts == ["", SID]


# ------------------------------------------------------------------ the client's start / stop

def test_foundry_client_start_and_stop_reach_the_component_api(monkeypatch, capsys):
    from foundry_client import __main__ as CLI
    seen = []

    def api(cfg, path, method="GET", body=None, timeout=10):
        seen.append((path, method))
        return {"label": "Rojo", "state": "stopped" if path.endswith("stop") else "running",
                "detail": "x"}
    monkeypatch.setattr(CLI, "_api", api)
    monkeypatch.setattr("foundry_client.config.load", lambda *a, **k: {"client": {}})
    monkeypatch.setattr("foundry_client.secrets.configure", lambda cfg: None)
    assert CLI.main(["stop", "rojo"]) == 0
    assert CLI.main(["start", "rojo"]) == 0
    assert seen == [("/api/components/rojo/stop", "POST"), ("/api/components/rojo/start", "POST")]
    assert "Rojo: stopped" in capsys.readouterr().out


# ------------------------------------------------------------------ the slot's scripts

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


def _posix(p) -> str:
    return str(p).replace("\\", "/")


def _fake_python(tmp_path) -> Path:
    """The slot's python: `-m foundry_client ...` (the upkeep account's client: restart, stop
    Rojo) is only written down, never sent to a real client; anything else runs for real."""
    log = tmp_path / "client.log"
    p = tmp_path / "fakepy"
    p.write_text("#!/usr/bin/env bash\n"
                 'if [ "$1" = -m ] && [ "$2" = foundry_client ]; then\n'
                 f'    echo "$3 $4" >> "{_posix(log)}"\n'
                 f'    echo "$(pwd -W 2>/dev/null || pwd)|${{PYTHONSAFEPATH:-}}" >> "{_posix(log)}.where"\n'
                 "    exit 0\n"
                 "fi\n"
                 f'exec "{_posix(sys.executable)}" "$@"\n', encoding="utf-8", newline="\n")
    return p


def _run(script_args, env, timeout=120, cwd=None):
    e = {k: v for k, v in os.environ.items() if k not in ("SLOT_PROJECT", "FOUNDRY_PROJECT")}
    return subprocess.run([BASH] + script_args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env={**e, **env}, cwd=cwd)


@needs_bash
def test_studio_reopen_guards_restarts_rojo_and_asks_the_client(tmp_path):
    be = FakeStudio()
    # v0.181.354 (D62, B-06): the Studio client's settings name the place the slot.env names
    reopen = _reopener(tmp_path, be, st=_settings(place_id=5, universe_id=6))
    srv = _server(tmp_path, ops={"reopen": R.reopen_op(Mgr(reopen), poll=0.01)})
    root = tmp_path / "slot"
    root.mkdir()
    (root / "slot.env").write_text("FOUNDRY_SLOT=w\nSLOT_PROJECT=mygame\nSLOT_GAME=MyGame\n",
                                   encoding="utf-8")
    home = tmp_path / "home"
    (home / ".config" / "foundry-slot").mkdir(parents=True)
    (home / ".config" / "foundry-slot" / "slot.env").write_text(
        "STUDIO_OPEN='roblox-studio:1+launchmode:edit+task:EditPlace+placeId:5+universeId:6'\n",
        encoding="utf-8")
    env = {"FOUNDRY_PY": _posix(_fake_python(tmp_path)), "FOUNDRY_DIR": _posix(ROOT),
           "FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_MCP_RELAY_FILE": str(srv.file),
           "USERPROFILE": str(home), "HOME": _posix(home), "FOUNDRY_TASK": "T9"}
    try:
        r = _run([str(WIN_DIR / "studio-reopen"), "--wait", "--expect-project", "other"], env)
        assert r.returncode == 9 and r.stdout.startswith("SLOT-GUARD this slot serves mygame, "
                                                         "not other"), r.stdout + r.stderr
        # called from inside a game copy holding a foundry_client package of its own: python
        # never imports it (it would run as the admin account), nor one in the folder it runs
        # from (without PYTHONSAFEPATH, `python -m` puts that folder first)
        game = tmp_path / "game"
        mark = tmp_path / "planted-ran"
        for where in (game, root):
            (where / "foundry_client").mkdir(parents=True)
            for mod in ("__init__.py", "mcp_relay.py"):
                (where / "foundry_client" / mod).write_text(
                    f"open({str(mark)!r}, 'w').write('x')\n", encoding="utf-8")
        r = _run([str(WIN_DIR / "studio-reopen"), "--wait", "--rojo", "--expect-project",
                  "MyGame"], env, cwd=str(game))
        assert r.returncode == 0, r.stdout + r.stderr
        assert "studio-reopen: Studio is back" in r.stdout and not mark.exists()
    finally:
        srv.stop()
    assert (tmp_path / "client.log").read_text(encoding="utf-8").split("\n")[0] == "restart rojo"
    assert ("launch", "roblox-studio:1+launchmode:edit+task:EditPlace+placeId:5+universeId:6") \
        in be.calls
    assert list(reopen.jobs.values())[-1]["task"] == "T9"


def _git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def slot(tmp_path):
    """A Windows slot's folder: slot.env, a bare mirror with slot/T1, a relay file, stand-ins
    for the slot's python and studio-reopen (both write what they were asked)."""
    root = tmp_path / "slot"
    root.mkdir()
    (root / "slot.env").write_text("FOUNDRY_SLOT=w\nSLOT_PROJECT=mygame\nSLOT_GAME=MyGame\n",
                                   encoding="utf-8")
    src = tmp_path / "src"
    src.mkdir()
    _git("init", "-q", "-b", "main", cwd=src)
    (src / "default.project.json").write_text("{}\n", encoding="utf-8")
    # text files as most game repos mark them: Git for Windows would check them out with CRLF
    (src / ".gitattributes").write_text("* text=auto\n", encoding="utf-8", newline="\n")
    (src / "a.lua").write_text("return 1\n", encoding="utf-8", newline="\n")
    _git("add", "-A", cwd=src)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one", cwd=src)
    _git("clone", "-q", "--bare", str(src), str(root / "MyGame.git"))
    _git("push", "-q", str(root / "MyGame.git"), "HEAD:refs/heads/slot/T1", cwd=src)
    (root / "relay").mkdir()
    (root / "relay" / "mcp-relay.json").write_text("{}", encoding="utf-8")
    reopen_log = tmp_path / "reopen.log"
    fr = tmp_path / "fake-reopen"
    fr.write_text("#!/usr/bin/env bash\n"
                  f'echo "reopen $FOUNDRY_TASK $*" >> "{_posix(reopen_log)}"\n'
                  'echo "studio-reopen: Studio is back (test)"\n', encoding="utf-8", newline="\n")
    env = {"FOUNDRY_SLOT_ROOT": _posix(root), "FOUNDRY_PY": _posix(_fake_python(tmp_path)),
           "FOUNDRY_STUDIO_REOPEN": _posix(fr), "FOUNDRY_TASK": "T1", "FOUNDRY_SLOT_NAP": "0",
           "HOME": _posix(tmp_path / "home")}

    def log(name):
        f = tmp_path / name
        out = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
        if f.exists():
            f.unlink()
        return out

    def commit(name, text):
        (src / name).write_text(text, encoding="utf-8", newline="\n")
        _git("add", "-A", cwd=src)
        _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name, cwd=src)
        _git("push", "-q", "-f", str(root / "MyGame.git"), "HEAD:refs/heads/slot/T1", cwd=src)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, capture_output=True,
                              text=True).stdout.strip()
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, capture_output=True,
                          text=True).stdout.strip()
    return {"root": root, "env": env, "log": log, "commit": commit, "head": head}


def _checkout(slot, *args):
    return _run([str(WIN_DIR / "slot-checkout"), *args], slot["env"])


@needs_bash
def test_slot_checkout_moves_the_game_copy_and_reopens_studio_through_the_client(slot):
    root, log = slot["root"], slot["log"]
    r = _checkout(slot, "slot/T1", "--expect-project", "other")
    assert r.returncode == 9 and "SLOT-GUARD this slot serves mygame, not other" in r.stdout
    r = _checkout(slot, "slot/T1", "--expect-project", "mygame")
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip().splitlines()[-1] == f"SLOT-CHECKOUT {slot['head']} OK (first checkout)"
    co = root / "work" / "MyGame"
    assert (co / "a.lua").read_bytes() == b"return 1\n"            # as committed (no CRLF)
    cfg = subprocess.run(["git", "-C", str(co), "config", "--get", "core.autocrlf"],
                         capture_output=True, text=True).stdout.strip()
    assert cfg == "false"
    assert log("client.log") == ["restart rojo"] and log("reopen.log") == ["reopen T1 --wait"]
    # the slot's python runs from the slot's folder, never with the game copy on its path
    assert log("client.log.where") == [f"{_posix(root)}|1"]
    # the same commit again: nothing restarted, nothing reopened
    r = _checkout(slot, "slot/T1")
    assert r.stdout.strip().endswith("OK (already there)") and not log("reopen.log")
    # a commit adding a file: Rojo restarted and Studio reopened (Rojo misses new files)
    sha = slot["commit"]("b.lua", "return 2\n")
    r = _checkout(slot, "slot/T1")
    assert r.stdout.strip().splitlines()[-1] == f"SLOT-CHECKOUT {sha} OK", r.stdout + r.stderr
    assert log("client.log") == ["restart rojo"] and log("reopen.log") == ["reopen T1 --wait"]
    # an edit only: Rojo syncs it, no reopen
    sha = slot["commit"]("b.lua", "return 3\n")
    r = _checkout(slot, "slot/T1")
    assert r.stdout.strip().endswith(f"{sha} OK") and not log("reopen.log")


@needs_bash
def test_slot_checkout_for_a_pushing_game_stops_rojo_and_goes_back(slot):
    root, log = slot["root"], slot["log"]
    assert _checkout(slot, "slot/T1").returncode == 0
    log("client.log"), log("reopen.log")
    sha = slot["commit"]("c.lua", "return 4\n")
    r = _checkout(slot, "slot/T1", "--sync", "mcp_push")
    assert r.stdout.strip().splitlines()[-1] == f"SLOT-CHECKOUT {sha} OK (sync mcp_push)"
    assert (root / ".foundry-sync").read_text(encoding="utf-8").strip() == "mcp_push"
    # leaving Rojo: it syncs this move first, then stops
    assert log("client.log") == ["restart rojo", "stop rojo"]
    assert log("reopen.log") == ["reopen T1 --wait"]
    sha = slot["commit"]("d.lua", "return 5\n")
    r = _checkout(slot, "slot/T1", "--sync", "mcp_push")
    assert r.stdout.strip().endswith(f"{sha} OK (sync mcp_push)")
    assert log("client.log") == ["stop rojo"] and not log("reopen.log")   # the push fills Studio
    # back to Rojo: the flag goes, Rojo is started again and Studio reopened
    r = _checkout(slot, "slot/T1")
    assert r.stdout.strip().endswith("OK (Rojo again)"), r.stdout + r.stderr
    assert not (root / ".foundry-sync").exists()
    assert log("client.log") == ["restart rojo"] and log("reopen.log") == ["reopen T1 --wait"]


@needs_bash
def test_slot_checkout_fails_at_once_without_the_studio_accounts_relay(slot):
    (slot["root"] / "relay" / "mcp-relay.json").unlink()
    r = _checkout(slot, "slot/T1")
    assert r.returncode == 4
    assert "the Studio account's Foundry Client runs no Studio MCP relay" in r.stdout
    assert "-StudioUser" in r.stdout and not (slot["root"] / "work").exists()


def test_the_slots_scripts_are_lf_and_executable():
    out = subprocess.run(["git", "ls-files", "-s", "--", "contrib/studio-slot/windows/"],
                         cwd=ROOT, capture_output=True, text=True).stdout
    modes = {ln.split("\t")[1].rsplit("/", 1)[-1]: ln.split()[0] for ln in out.splitlines()}
    for name in ("slot-checkout", "studio-reopen"):
        assert modes.get(name) == "100755", modes
        assert b"\r\n" not in (WIN_DIR / name).read_bytes()
