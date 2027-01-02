"""v0.181.372: the client's restart has one owner (systemd for the Linux service, else the
helper), and an update that breaks at any step is undone, the client's own start included."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

from foundry_client import __main__ as M
from foundry_client import autostart, selfrestart
from foundry_client import selfupdate as U
from tests.client.test_selfupdate_v257 import (FakeOps, commit, env, g, no_release_key,  # noqa: F401
                                               paused, release, repos, run, updater)

pytestmark = pytest.mark.usefixtures("no_release_key")

CLIENT = """
import http.server, os, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(401); self.end_headers(); self.wfile.write(b"%s")
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(os.environ["FC_PORT"])), H).serve_forever()
"""


def _started_here(pid: int, repo) -> bool:
    """Is the port's owner the stand-in client this test's helper started (it runs from the
    test's own checkout)? Whatever else holds the port by now is not this test's to end."""
    try:
        import psutil
        p = psutil.Process(pid)
        where = os.path.normcase(os.path.abspath(str(repo)))
        return os.path.normcase(os.path.abspath(p.cwd())) == where or \
            any(where in os.path.normcase(str(x)) for x in p.cmdline())
    except Exception:                                             # noqa: BLE001
        return False


def test_only_a_process_from_the_tests_own_folder_counts_as_started_here(tmp_path):
    """This process runs from the repo, not from tmp_path; a pid that is nobody is nobody's."""
    pytest.importorskip("psutil")        # (without it nothing counts, so nothing is ended)
    assert _started_here(os.getpid(), os.getcwd()) is True
    assert _started_here(os.getpid(), tmp_path / "elsewhere") is False
    assert _started_here(0x7FFFFFF0, os.getcwd()) is False


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def stack(tmp_path, monkeypatch):
    """A checkout whose old commit has a client that answers; the journal of an update."""
    repo = tmp_path / "app"
    repo.mkdir()
    g(repo, "init", "-q", "-b", "main")
    old = commit(repo, {"foundry_client/__init__.py": "", "foundry_client/__main__.py": CLIENT % "old"}, "old")
    port = free_port()
    monkeypatch.setenv("FC_PORT", str(port))
    journal = tmp_path / "client-update.json"
    pids = tmp_path / "pids"

    def go(new_code: str, wait: float = 6) -> tuple:
        new = commit(repo, {"foundry_client/__main__.py": new_code}, "new")
        journal.write_text(json.dumps({"job": {"id": "j", "phase": "verifying_client", "sha": new,
                                               "prior_sha": old}}), encoding="utf-8")
        # its output to a file: the client it starts keeps a pipe open for as long as it runs
        out = tmp_path / "helper.log"
        with open(out, "wb") as fh:
            r = subprocess.run([sys.executable, "-c", selfrestart.HELPER, str(port), str(repo),
                                sys.executable, "start", str(journal), str(wait)],
                               stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, timeout=120)
        assert r.returncode == 0, out.read_text(errors="replace")
        return json.loads(journal.read_text(encoding="utf-8"))["job"], old, new

    def body(limit=20.0) -> str:
        end = time.time() + limit
        while time.time() < end:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
            except urllib.error.HTTPError as e:
                return e.read().decode()
            except OSError:
                time.sleep(0.2)
        return ""
    yield repo, go, body
    from foundry_client.probe import port_owner_pid
    pid = port_owner_pid(port)
    if pid and _started_here(pid, repo):
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    del pids


@pytest.mark.parametrize("code", ["import sys; sys.exit(1)", "import time; time.sleep(60)",
                                  "this is no python"])
def test_a_new_client_that_does_not_answer_gives_way_to_the_old_one(stack, code):
    repo, go, body = stack
    job, old, _ = go(code)
    assert g(repo, "rev-parse", "HEAD") == old
    assert "did not answer" in job["client_failed"]
    assert body() == "old"


def test_a_new_client_that_answers_is_left_alone(stack):
    repo, go, body = stack
    job, _, new = go(CLIENT % "new", wait=30)
    assert "client_failed" not in job and g(repo, "rev-parse", "HEAD") == new and body() == "new"


# --------------------------------------------------------------- the update's own steps

def test_the_projects_wait_until_the_new_client_answers(env):
    cfg, origin, deploy = env
    release(origin, "0.1.2")
    ops = FakeOps(cfg, deploy)
    job = run(updater(cfg, ops)[0])
    assert job["phase"] == "verifying_client" and set(paused(cfg).values()) == {True}
    asked = []
    ops.client_answers = lambda: asked.append(1) or len(asked) > 2
    done = updater(cfg, ops, current="0.1.2")[0].run_job()
    assert done["status"] == "done" and len(asked) == 3 and set(paused(cfg).values()) == {False}


def test_the_client_that_was_put_back_undoes_the_rest(env):
    cfg, origin, deploy = env
    old = g(deploy, "rev-parse", "HEAD")
    release(origin, "0.1.2")
    ops = FakeOps(cfg, deploy)
    up = updater(cfg, ops)[0]
    run(up)
    d = up.load()
    d["job"]["client_failed"] = "the new client did not answer within 90 s"
    up.save(d)
    g(deploy, "checkout", "-q", "--detach", old)              # as the helper does
    ops.calls.clear()
    done = updater(cfg, ops, current="0.1.1")[0].run_job()
    assert done["status"] == "rolled_back" and "did not answer" in done["error"]
    assert ("restart", "coordinator") in ops.calls and ops.hb["release"] == "0.1.1"
    assert set(paused(cfg).values()) == {False}


@pytest.mark.parametrize("where", ["checkout", "coordinator", "client"])
@pytest.mark.parametrize("fault", [RuntimeError("no such process"), OSError("file in use"),
                                   subprocess.TimeoutExpired("git", 1)])
def test_any_error_after_the_checkout_moved_is_undone(env, monkeypatch, where, fault):
    cfg, origin, deploy = env
    old = g(deploy, "rev-parse", "HEAD")
    release(origin, "0.1.2", {"new_module.py": "x = 1\n"})
    ops = FakeOps(cfg, deploy)
    real_git, real_restart = U.git, ops.restart
    hit = []

    def git(repo, *a, **k):
        if where == "checkout" and "checkout" in a and not hit:
            hit.append(1)
            # cut off half way: a new file is there, HEAD and the index are not moved
            (deploy / "new_module.py").write_bytes(b"x = 1\n")
            (deploy / "app.py").write_text("half", encoding="utf-8")
            (deploy / ".git" / "index.lock").write_text("")
            raise fault
        return real_git(repo, *a, **k)

    def restart(name):
        if where == "coordinator" and not hit:
            hit.append(1)
            raise fault
        return real_restart(name)

    def restart_client(dep, journal=""):
        hit.append(1)
        raise fault
    monkeypatch.setattr(U, "git", git)
    ops.restart = restart
    if where == "client":
        ops.restart_client = restart_client
    job = run(updater(cfg, ops)[0])
    assert hit and job["status"] == "rolled_back", job
    assert g(deploy, "rev-parse", "HEAD") == old and g(deploy, "status", "--porcelain") == ""
    assert not (deploy / "new_module.py").exists()
    assert set(paused(cfg).values()) == {False}


def test_an_own_file_with_a_new_files_name_is_kept(env):
    cfg, origin, deploy = env
    old = g(deploy, "rev-parse", "HEAD")
    sha = release(origin, "0.1.2", {"new_module.py": "x = 1\n"})
    g(deploy, "fetch", "-q", "origin")
    (deploy / "new_module.py").write_text("mine\n", encoding="utf-8")
    U.put_back(str(deploy), old, sha)
    assert (deploy / "new_module.py").read_text(encoding="utf-8") == "mine\n"


def test_a_release_that_cannot_be_fetched_now_is_tried_again(env):
    cfg, origin, deploy = env
    release(origin, "0.1.2")
    cfg["client"]["auto_update"] = True
    g(deploy, "remote", "set-url", "origin", str(origin) + "-gone")
    now = [1000.0]
    up = updater(cfg, FakeOps(cfg, deploy), clock=lambda: now[0])[0]
    up._spawn = lambda: None
    assert up.maybe_auto()["ok"]
    assert up.run_job()["status"] == "failed"
    assert up.load()["auto_failed"] == [] and up.maybe_auto() is None
    g(deploy, "remote", "set-url", "origin", str(origin))
    now[0] += U.SOURCE_WAIT_S + 1
    assert up.maybe_auto()["ok"]


# --------------------------------------------------------------- the unit and the port

OLD_UNIT = ("[Unit]\nDescription=Foundry Client (Kilo server, coordinator, Rojo)\n"
            "After=network-online.target\nWants=network-online.target\n\n"
            "[Service]\nType=simple\nExecStart=/srv/foundry/venv/bin/python -m foundry_client run --headless\n"
            "WorkingDirectory=/srv/foundry/app\nRestart=on-failure\nRestartSec=10\n\n"
            "[Install]\nWantedBy=default.target\n")


def test_an_older_unit_gets_the_new_restart_rules_and_keeps_the_rest():
    new = autostart.refreshed(OLD_UNIT)
    for line in ("KillMode=process", f"RestartForceExitStatus={selfrestart.RESTART_EXIT}",
                 "Restart=on-failure", "RestartSec=5",
                 "ExecStart=/srv/foundry/venv/bin/python -m foundry_client run --headless",
                 "WorkingDirectory=/srv/foundry/app", "WantedBy=default.target"):
        assert new.splitlines().count(line) == 1, line
    assert "RestartSec=10" not in new and new.index("KillMode") < new.index("[Install]")
    assert autostart.refreshed(new) == new
    assert autostart.refreshed("[Service]\nExecStart=/bin/true\n") == "[Service]\nExecStart=/bin/true\n"


@pytest.mark.parametrize("service,journal", [(True, ""), (True, "j.json"), (False, ""),
                                             (False, "j.json")])
def test_who_starts_the_next_client(monkeypatch, service, journal):
    from types import SimpleNamespace
    spawned, exits = [], []
    monkeypatch.setattr(autostart, "is_service", lambda: service)
    monkeypatch.setattr(selfrestart, "spawn_successor",
                        lambda port, **kw: spawned.append(kw) or 5)
    monkeypatch.setattr(selfrestart, "exit_soon", lambda mgr, **kw: exits.append(kw["code"]))
    mgr = SimpleNamespace(cfg={"client": {"api_port": 1}})
    selfrestart.restart(mgr, journal=journal)
    assert exits == [selfrestart.RESTART_EXIT if service else 0]
    assert [k["service"] for k in spawned] == ([] if service and not journal else [service])


def test_one_program_holds_the_port():
    port = free_port()
    held = M._take_port("127.0.0.1", port)
    try:
        assert held is not None and M._take_port("127.0.0.1", port, wait=0.2) is None
    finally:
        held.close()
    again = M._take_port("127.0.0.1", port, wait=5)
    assert again is not None
    again.close()


def test_a_client_that_finds_its_port_taken_starts_nothing(monkeypatch, capsys):
    import copy

    from foundry_client import api, config, manager
    monkeypatch.setattr(manager, "Manager", lambda cfg: pytest.fail("it started a stack"))
    monkeypatch.setattr(api, "load_token", lambda: "t")
    monkeypatch.setattr(M, "_running", lambda cfg: False)
    monkeypatch.setattr(M, "_take_port", lambda host, port: None)
    cfg = copy.deepcopy(config.DEFAULTS)
    assert M.cmd_run(cfg, headless=True, no_start=False) == 1
    assert "in use" in capsys.readouterr().out


def _run_headless(monkeypatch, stop_at):
    """`run --headless` with a stop (SIGTERM) at one point of its start; returns what was done."""
    import copy
    import signal
    from types import SimpleNamespace

    from foundry_client import api, autostart, config, manager, mcp_relay, relay
    did, handler = [], []

    def at(name, back=None):
        def f(*a, **k):
            did.append((name, k) if name == "shutdown" else name)
            if name == stop_at:
                handler[0](15, None)
            return back
        return f
    monkeypatch.setattr(signal, "signal", lambda s, h: handler.append(h))
    monkeypatch.setattr(api, "load_token", at("token", "t"))
    monkeypatch.setattr(api, "create_app", at("app"))
    monkeypatch.setattr(M, "_running", lambda cfg: False)
    monkeypatch.setattr(M, "_take_port", at("port", SimpleNamespace(close=at("port closed"))))
    monkeypatch.setattr(M.time, "sleep", at("waits"))
    monkeypatch.setattr("uvicorn.Config", lambda *a, **k: None)
    monkeypatch.setattr("uvicorn.Server", lambda c: SimpleNamespace(run=lambda **k: None))
    monkeypatch.setattr(manager, "Manager", lambda cfg: SimpleNamespace(
        start_all=at("start"), start_thread=at("thread"), shutdown=at("shutdown")))
    monkeypatch.setattr(relay, "start_if_enabled", at("relay"))
    for n in ("follow_setting", "keep", "shutdown"):
        monkeypatch.setattr(mcp_relay, n, lambda *a: None)
    for n, v in (("hand_to_service", False), ("refresh_service", None), ("is_service", True)):
        monkeypatch.setattr(autostart, n, lambda v=v: v)
    monkeypatch.setattr(autostart, "end_the_rest", at("the rest"))
    monkeypatch.setattr(config, "config_path", lambda: SimpleNamespace(is_file=lambda: True))
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["client"]["open_settings_on_start"] = False
    assert M.cmd_run(cfg, headless=True, no_start=False) == 0
    return did


@pytest.mark.parametrize("stop_at", ["token", "port"])
def test_a_stop_before_anything_runs_ends_what_an_earlier_client_started(monkeypatch, stop_at):
    did = _run_headless(monkeypatch, stop_at)
    assert did[-2:] == ["port closed", "the rest"] and "start" not in did


@pytest.mark.parametrize("stop_at", ["start", "thread", "app", "relay", "waits"])
def test_a_stop_while_the_client_starts_ends_everything(monkeypatch, stop_at):
    did = _run_headless(monkeypatch, stop_at)
    assert did[-2:] == [("shutdown", {"stop_components": True, "adopted": True}), "the rest"]
    assert ("waits" in did) == (stop_at == "waits")          # noted in the start, and ended after it
