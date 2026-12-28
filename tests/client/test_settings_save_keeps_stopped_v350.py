"""v0.181.350: a settings save through the running client (the Settings page's Save, PUT
/api/settings; `foundry-client set-rojo-project`) starts only a component that save switches
on, with the enabled components it waits for (`after`). Before, it started every enabled
component that was stopped, also one stopped by hand (Kilo, OpenCode) or by a Windows slot's
reseed (Rojo). A running component keeps running on its old settings until its next restart,
and one switched off stops, as before. The answer names what the save started (`started`) and
the enabled components it left stopped (`left_stopped`, also in its note)."""
import copy
import sys

import pytest
from fastapi.testclient import TestClient

from foundry_client import __main__ as cli
from foundry_client import api, config, secrets
from foundry_client import components as C
from foundry_client.manager import Manager

TOK = "t" * 40
H = {"X-Client-Token": TOK}


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(secrets, "_kr", lambda: None)          # never the real OS keyring
    for k in ("KILO_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD", "FOUNDRY_KEY_OPENCODE"):
        monkeypatch.setenv(f"FOUNDRY_CLIENT_SECRET_{k}", "x")
    c = copy.deepcopy(config.DEFAULTS)
    (tmp_path / "game").mkdir()
    (tmp_path / "profiles").mkdir()
    c["client"]["state_dir"] = str(tmp_path / "state")
    c["workspace"].update(game=str(tmp_path / "game"), profiles=str(tmp_path / "profiles"))
    c["components"]["kilo"]["path"] = sys.executable           # any existing file
    c["components"]["opencode"]["path"] = sys.executable
    c["components"]["rojo"].update(enabled=True, path=sys.executable)
    c["components"]["coordinator"]["enabled"] = False
    c["components"]["supervisor"]["enabled"] = False
    config.save(c)
    return c


class FakeProc:
    n = 0

    def __init__(self, argv, **kw):
        FakeProc.n += 1
        self.pid, self.argv, self.code = 5000 + FakeProc.n, argv, None

    def poll(self):
        return self.code


@pytest.fixture()
def stack(cfg, monkeypatch):
    """A manager with Kilo and Rojo running (launched by it), its starts and stops captured,
    and the client's API app over it."""
    launched: list = []
    m = Manager(cfg, popen=lambda argv, **kw: launched.append(FakeProc(argv)) or launched[-1])
    # a component is healthy while the process the manager launched for it runs
    for name, fn in (("kilo", "kilo_health"), ("opencode", "opencode_health"),
                     ("rojo", "rojo_health")):
        monkeypatch.setattr(C, fn, lambda port, _n=name: (m.procs[_n].p is not None, "stand-in"))
    monkeypatch.setattr(C, "port_open", lambda *a, **kw: False)   # never this PC's real ports
    stops: list = []
    real_stop = m.stop
    m.stop = lambda name: stops.append(name) or real_stop(name)
    m.start_all()
    m.step()
    assert {n for n, pr in m.procs.items() if pr.p is not None} == {"kilo", "rojo"}
    c = TestClient(api.create_app(m, TOK), base_url="http://127.0.0.1")
    return m, c, launched, stops


def _running(m) -> set:
    return {n for n, pr in m.procs.items() if pr.p is not None and pr.p.poll() is None}


def test_a_component_stopped_by_hand_stays_stopped_on_an_unrelated_save(stack, tmp_path):
    m, c, launched, stops = stack
    m.stop("kilo")                                  # the owner stops Kilo on the client's page
    stops.clear()
    before = len(launched)
    r = c.put("/api/settings", headers=H,
              json={"settings": {"client": {"update_check_minutes": 90}}})
    assert r.status_code == 200, r.text
    assert config.load()["client"]["update_check_minutes"] == 90
    assert m.procs["kilo"].want is False and not stops
    m.step()
    m.step()
    assert len(launched) == before and _running(m) == {"rojo"}
    assert m.status("kilo")["state"] == "stopped"


def test_set_rojo_project_through_the_running_client_leaves_a_stopped_rojo_stopped(
        stack, cfg, tmp_path, monkeypatch, capsys):
    """A Windows slot's reseed stops Rojo; the moved checkout points it at the new game's copy
    (set-rojo-project) and restarts it itself: the save must not start it on the old copy."""
    m, c, launched, stops = stack
    m.stop("rojo")
    m.stop("kilo")
    stops.clear()

    def via_app(cfg_, path, method="GET", body=None, timeout=10):
        r = c.request(method, path, headers=H, json=body)
        assert r.status_code == 200, (path, r.text)
        return r.json()
    monkeypatch.setattr(cli, "_api", via_app)
    proj = str(tmp_path / "work" / "Other")
    before = len(launched)
    assert cli._set_rojo_project(cfg, proj) == 0
    assert "from its next restart" in capsys.readouterr().out
    assert config.load()["components"]["rojo"]["project"] == proj
    assert m.procs["rojo"].want is False and m.procs["kilo"].want is False and not stops
    m.step()
    assert len(launched) == before and not _running(m)
    # the checkout's own restart starts it, on the new copy
    m.restart("rojo", force=True)
    assert _running(m) == {"rojo"} and m.procs["rojo"].spec.cwd == proj
    assert launched[-1].argv[1] == "serve"


def test_a_component_this_save_switches_on_starts(stack):
    m, c, launched, stops = stack
    m.stop("kilo")                                  # stopped by hand: not this save's business
    stops.clear()
    r = c.put("/api/settings", headers=H,
              json={"settings": {"components": {"opencode": {"enabled": True}}}})
    assert r.status_code == 200, r.text
    assert r.json()["started"] == ["opencode"] and r.json()["left_stopped"] == ["kilo"]
    assert "started opencode" in r.json()["note"]
    assert "kilo is stopped: start it on Status" in r.json()["note"]
    assert m.procs["opencode"].want is True and m.procs["kilo"].want is False and not stops
    m.step()
    assert _running(m) == {"rojo", "opencode"}
    # the same save again changes nothing (opencode was enabled before it)
    m.stop("opencode")
    stops.clear()
    r = c.put("/api/settings", headers=H,
              json={"settings": {"components": {"opencode": {"enabled": True}}}})
    assert r.status_code == 200 and m.procs["opencode"].want is False
    assert r.json()["started"] == [] and r.json()["left_stopped"] == ["kilo", "opencode"]
    assert "kilo and opencode are stopped: start them on Status" in r.json()["note"]
    m.step()
    assert _running(m) == {"rojo"}


def test_a_running_component_whose_settings_changed_keeps_running_until_its_restart(stack):
    """As before: a save rebuilds its command line, the process keeps running; the next
    restart uses the new settings (the answer's note says so)."""
    m, c, launched, stops = stack
    kilo = m.procs["kilo"].p
    r = c.put("/api/settings", headers=H,
              json={"settings": {"components": {"kilo": {"args": ["--print-logs"]}}}})
    assert r.status_code == 200, r.text
    assert "after their next restart" in r.json()["note"]
    m.step()
    assert m.procs["kilo"].p is kilo and kilo.poll() is None and not stops
    assert m.procs["kilo"].want is True and m.procs["kilo"].restarts == 0
    assert "--print-logs" in m.procs["kilo"].spec.argv
    m.restart("kilo", force=True)
    assert m.procs["kilo"].restarts == 1 and m.procs["kilo"].p is not kilo
    assert "--print-logs" in launched[-1].argv


def test_a_component_this_save_switches_off_stops(stack):
    m, c, launched, stops = stack
    r = c.put("/api/settings", headers=H,
              json={"settings": {"components": {"rojo": {"enabled": False}}}})
    assert r.status_code == 200, r.text
    assert stops == ["rojo"] and m.procs["rojo"].want is False
    m.step()
    assert _running(m) == {"kilo"}
    assert m.status("rojo")["state"] == "stopped" and m.status("rojo")["detail"] == "disabled"


def test_the_settings_pages_whole_document_save_leaves_a_hand_stopped_component_stopped(stack):
    """The Settings page's real path: GET /api/settings, then the whole document back with its
    rev (every component's `enabled` in it, unchanged)."""
    m, c, launched, stops = stack
    m.stop("kilo")
    stops.clear()
    g = c.get("/api/settings", headers=H)
    assert g.status_code == 200, g.text
    doc = g.json()["settings"]
    assert doc["components"]["kilo"]["enabled"] is True
    doc["client"]["update_check_minutes"] = 45
    before = len(launched)
    r = c.put("/api/settings", headers=H, json={"settings": doc, "rev": g.json()["rev"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["started"] == [] and body["left_stopped"] == ["kilo"]
    assert "kilo is stopped: start it on Status" in body["note"]
    assert config.load()["client"]["update_check_minutes"] == 45
    assert m.procs["kilo"].want is False and m.procs["rojo"].want is True and not stops
    m.step()
    m.step()
    assert len(launched) == before and _running(m) == {"rojo"}


def test_a_crashed_component_waiting_to_retry_stays_wanted_after_an_unrelated_save(stack):
    m, c, launched, stops = stack
    kilo = m.procs["kilo"].p
    kilo.code = 1                                   # Kilo exits on its own
    m.step()
    pr = m.procs["kilo"]
    assert pr.p is None and pr.want is True and pr.fails == 1 and pr.state == "error"
    r = c.put("/api/settings", headers=H,
              json={"settings": {"client": {"update_check_minutes": 90}}})
    assert r.status_code == 200, r.text
    # still wanted: not "left stopped", not started by the save, its retry not reset
    assert r.json()["started"] == [] and r.json()["left_stopped"] == []
    assert "stopped" not in r.json()["note"]
    assert pr.want is True and pr.fails == 1 and not stops
    base = m.clock()
    m.clock = lambda: base + 3600                   # past its backoff
    before = len(launched)
    m.step()
    assert len(launched) == before + 1 and pr.p is launched[-1] and pr.p is not kilo
    assert _running(m) == {"kilo", "rojo"}


def test_a_save_switching_on_a_dependent_starts_its_stopped_dependency_first(
        stack, monkeypatch):
    """The coordinator waits for Kilo (`after`); the manager waits only for a dependency it
    wants, so a coordinator switched on while Kilo is enabled but stopped would start alone."""
    m, c, launched, stops = stack
    monkeypatch.setenv("FOUNDRY_CLIENT_SECRET_FOUNDRY_COORDINATOR_KEY", "x")
    assert m.procs["coordinator"].spec.after == ["kilo"]
    m.stop("kilo")
    stops.clear()
    before = len(launched)
    r = c.put("/api/settings", headers=H,
              json={"settings": {"components": {"coordinator": {"enabled": True}}}})
    assert r.status_code == 200, r.text
    assert r.json()["started"] == ["kilo", "coordinator"] and r.json()["left_stopped"] == []
    assert "started kilo and coordinator" in r.json()["note"]
    assert m.procs["kilo"].want is True and m.procs["coordinator"].want is True and not stops
    # the supervisor (after the coordinator) is not enabled: nothing starts it
    assert m.procs["supervisor"].want is False
    m.step()                                        # Kilo starts; the coordinator waits for it
    kilo = m.procs["kilo"].p
    assert kilo is not None and launched[before] is kilo
    assert m.procs["coordinator"].p is None
    assert m.status("coordinator")["state"] == "waiting"
    m.step()                                        # Kilo answers: the coordinator starts
    coord = m.procs["coordinator"].p
    assert coord is not None and launched.index(coord) > launched.index(kilo)
    assert m.procs["supervisor"].p is None


def test_a_page_save_whose_revision_went_stale_while_it_waited_is_refused(
        stack, tmp_path, monkeypatch):
    """The page's revision passes the quick check, then another save (set-rojo-project, which
    sends none) commits before this one gets the settings lock: the page's whole document
    must not put the old Rojo project back."""
    m, c, launched, stops = stack
    doc = c.get("/api/settings", headers=H).json()
    proj = str(tmp_path / "work" / "Other")
    real = api.run_in_threadpool

    async def other_save_first(fn, *a, **kw):
        assert fn(dict(components={"rojo": {"project": proj}})).get("ok")   # commits first
        return await real(fn, *a, **kw)
    monkeypatch.setattr(api, "run_in_threadpool", other_save_first)
    r = c.put("/api/settings", headers=H, json={"settings": doc["settings"], "rev": doc["rev"]})
    assert r.status_code == 409 and r.json().get("stale") is True, r.text
    assert config.load()["components"]["rojo"]["project"] == proj
    monkeypatch.setattr(api, "run_in_threadpool", real)
    fresh = c.get("/api/settings", headers=H).json()          # reloaded, it saves
    r = c.put("/api/settings", headers=H, json={"settings": fresh["settings"], "rev": fresh["rev"]})
    assert r.status_code == 200, r.text
    assert config.load()["components"]["rojo"]["project"] == proj
