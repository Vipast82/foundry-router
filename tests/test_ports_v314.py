"""v0.181.314: ports picked, not fixed (Roblox game factory plan 9.2 item 4)."""

import socket
from pathlib import Path

from foundry_client import ports as P


def test_the_usual_port_when_free_else_the_next_free_one():
    busy = {4096, 4121, 47811}
    assert P.pick(4120, busy=lambda p: p in busy) == 4120
    assert P.pick(47811, busy=lambda p: p in busy) == 47812
    # Kilo's next free port skips 4097-4116 (a Kilo daemon scans them)
    assert P.pick(4096, busy=lambda p: p in busy) == 4117
    # nothing free in the span: the usual port (the component reports the clash)
    assert P.pick(34872, busy=lambda p: True) == 34872


def test_one_install_never_gives_a_port_out_twice():
    busy = {34872}
    got = P.pick_all({"rojo": 34872, "push_bridge": 34873}, busy=lambda p: p in busy)
    assert got == {"rojo": 34873, "push_bridge": 34874}
    assert P.pick_all({"client": 47811}, busy=lambda p: False) == {"client": 47811}


def test_in_use_sees_a_listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        port = s.getsockname()[1]
        assert P.in_use(port) is True
    finally:
        s.close()
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    assert P.in_use(port) is False


# ------------------------------------------------------------------ wired into the install

import tomllib  # noqa: E402

import pytest  # noqa: E402

from foundry_client import config, secrets, workstation as W  # noqa: E402
from tests.test_workstation_client import EXAMPLE, _enr  # noqa: E402

KIT_EXAMPLE = EXAMPLE.parents[1] / "roblox" / "project.example.toml"


@pytest.fixture()
def guarded(tmp_path, monkeypatch):
    """Never this PC's own client.toml or keyring."""
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "guard-client.toml"))
    monkeypatch.setenv("FOUNDRY_CLIENT_SECRET_STORE", "file")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    secrets.configure({"client": {"secret_store": "file",
                                  "secrets_file": str(tmp_path / "secrets.json")}})
    yield tmp_path
    secrets.configure({"client": {}})


def test_a_fresh_install_records_only_the_ports_that_moved(guarded, monkeypatch):
    busy = {47811, 4096, 34872}                          # Rojo's too: Rojo is never moved
    monkeypatch.setattr(P, "busy_for_us", lambda p: p in busy)
    cfgp = guarded / "client.toml"
    res = W.apply(_enr(studio_sync="rojo"), root=str(guarded / "srv"), secret_store="file",
                  home=str(guarded / "home"), cfg_path=cfgp)
    assert res["ports_moved"] == {"client": 47812, "kilo": 4117}
    raw = tomllib.loads(cfgp.read_text(encoding="utf-8"))
    assert raw["client"]["api_port"] == 47812 and raw["components"]["kilo"]["port"] == 4117
    assert raw["components"]["rojo"]["port"] == 34872    # the clash is reported, as before
    # a re-run never moves a port
    busy.update({47812, 4117})
    res = W.apply(_enr(studio_sync="rojo"), root=str(guarded / "srv"), secret_store="file",
                  home=str(guarded / "home"), cfg_path=cfgp)
    assert res["ports_moved"] == {} and config.load(cfgp)["client"]["api_port"] == 47812


def test_free_ports_leave_client_toml_as_it_always_was(guarded, monkeypatch):
    monkeypatch.setattr(P, "busy_for_us", lambda p: False)
    cfgp = guarded / "client.toml"
    W.apply(_enr(), root=str(guarded / "srv"), secret_store="file", home=str(guarded / "home"),
            cfg_path=cfgp)
    raw = tomllib.loads(cfgp.read_text(encoding="utf-8"))
    assert raw["client"]["api_port"] == 47811 and raw["components"]["kilo"]["port"] == 4096
    assert raw["components"]["opencode"]["port"] == 4120


def test_project_toml_follows_the_ports_and_the_studio_sync(guarded):
    L = W.layout(str(guarded / "srv"), "animaluprising")
    raw = tomllib.loads(W.project_toml(EXAMPLE.read_text(encoding="utf-8"), _enr(), L,
                                       kilo_port=4117))
    assert raw["client"]["url"] == "http://127.0.0.1:4117"
    assert any(":34872" in e for e in raw["automation"]["preflight_endpoints"])
    # unchanged ports: the file AU's example always gave
    same = tomllib.loads(W.project_toml(EXAMPLE.read_text(encoding="utf-8"), _enr(), L))
    assert same["client"]["url"] == "http://127.0.0.1:4096"
    assert any(":34872" in e for e in same["automation"]["preflight_endpoints"])
    # a game that does not sync with Rojo: no Rojo probe (its own [roblox] studio_sync, else
    # the router's answer)
    text = ('id = "crash"\n[roblox]\nstudio_sync = "mcp_push"\n[client]\nkind = "kilo"\n'
            '[automation]\npreflight_endpoints = ["rojo=http://127.0.0.1:34872/api/rojo", '
            '"local=http://127.0.0.1:8080/health"]\n')
    off = tomllib.loads(W.project_toml(text, _enr(project="crash"), W.layout(str(guarded), "crash")))
    assert off["automation"]["preflight_endpoints"] == ["local=http://127.0.0.1:8080/health"]
    # read as the coordinator reads it: "Rojo" is Rojo, an unknown value is Rojo
    for v in ("Rojo", "nonsense"):
        kept = tomllib.loads(W.project_toml(text.replace('"mcp_push"', f'"{v}"'),
                                            _enr(project="crash", studio_sync="manual"),
                                            W.layout(str(guarded), "crash")))
        assert len(kept["automation"]["preflight_endpoints"]) == 2, v
    text2 = text.replace('[roblox]\nstudio_sync = "mcp_push"\n', "")
    off = tomllib.loads(W.project_toml(text2, _enr(project="crash", studio_sync="manual"),
                                       W.layout(str(guarded), "crash")))
    assert off["automation"]["preflight_endpoints"] == ["local=http://127.0.0.1:8080/health"]


def test_the_router_says_how_the_project_syncs_studio():
    from types import SimpleNamespace

    from foundry_router import machines
    docs = {"kit": {"doc": {"settings": {"roblox": {"studio_sync": "MCP_PUSH"}}}},
            "au": {"doc": {"settings": {"animaluprising": {"proxy_port": 1}}}},
            "plain": {"doc": {"settings": {"workspace": {}}}}}
    svc = SimpleNamespace(automation=SimpleNamespace(deployed=lambda p: docs.get(p)))
    assert machines._studio_sync(svc, "kit") == "mcp_push"
    assert machines._studio_sync(svc, "au") == "rojo"          # unset: Rojo, as always
    assert machines._studio_sync(svc, "plain") == "" and machines._studio_sync(svc, "x") == ""
    src = (Path(machines.__file__)).read_text(encoding="utf-8")
    assert '"studio_sync": _studio_sync(svc, project)' in src     # (v0.181.323: owner after it)


def test_a_port_held_by_this_client_or_its_children_is_not_busy(monkeypatch):
    import os
    import subprocess
    import sys
    assert P.ours(os.getpid()) and not P.ours(None) and not P.ours(0)
    try:
        import psutil  # noqa: F401
    except ImportError:
        return
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert P.ours(child.pid)
    finally:
        child.kill()
        child.wait()
