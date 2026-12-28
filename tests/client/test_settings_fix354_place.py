"""v0.181.354 fix round 1 (D62, B-06): a settings save from memory no longer puts an old Studio
place back into client.toml.

account-setup.ps1 -PlaceOnly runs at every reseed, as the Studio account, and rewrites the
[studio] place keys (auto_reopen, place_id, universe_id, never_place_ids) in client.toml through
`python -P -m foundry_client workstation settings --settings <file> --report-change --force-all`.
The running client keeps its old settings in memory, and every save it makes from memory wrote
them all back: the router turning a component on or off (relay `client_service_enable`) and
PUT /api/settings (the Settings page's Save, set-rojo-project). The reopen, which reads the
place from the file, then refused the new place until the next reseed. Now each such save takes
those four keys from the file first (Manager.place_from_disk), unless the save itself changes
one (names it with a value other than the one in memory), and memory follows the file.

Through the entry points: a real Manager built from a real client.toml (FOUNDRY_CLIENT_CONFIG in
tmp_path), the client's API app with its test client, the relay's action handling (claim, then
handle) with the router's answers stood in, and the file changed by the real
`foundry_client workstation settings --force-all` CLI. Nothing is started."""
import copy
import json
import sys

import pytest
from fastapi.testclient import TestClient

from foundry_client import api, config, secrets
from foundry_client import components as C
from foundry_client import relay as RL
from foundry_client.manager import STUDIO_DISK_KEYS, Manager

TOK = "t" * 40
H = {"X-Client-Token": TOK}


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_CLIENT_CONFIG", str(tmp_path / "client.toml"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(secrets, "_kr", lambda: None)          # never the real OS keyring
    monkeypatch.setattr(C, "port_open", lambda *a, **kw: False)   # never this PC's real ports
    c = copy.deepcopy(config.DEFAULTS)
    (tmp_path / "game").mkdir()
    (tmp_path / "profiles").mkdir()
    c["client"]["state_dir"] = str(tmp_path / "state")
    c["workspace"].update(game=str(tmp_path / "game"), profiles=str(tmp_path / "profiles"))
    for n in c["components"]:
        c["components"][n]["enabled"] = False
    c["components"]["rojo"].update(enabled=True, path=sys.executable)   # any existing file
    c["studio"].update(auto_reopen=True, place_id=5, universe_id=6, never_place_ids=[9],
                       title_match="[SLOT-")
    config.save(c)
    return c


class NoProc:
    def __init__(self, *a, **kw):
        raise AssertionError("nothing is started in these tests")


def _client():
    """The client as it starts: settings loaded from client.toml once, then kept in memory."""
    m = Manager(config.load(), popen=NoProc)
    return m, TestClient(api.create_app(m, TOK), base_url="http://127.0.0.1")


def _account_setup_place_only(tmp_path, place, universe, never=(9, 77), reopen=True):
    """What account-setup.ps1 -PlaceOnly runs as the Studio account: the real CLI."""
    from foundry_client.__main__ import main
    want = tmp_path / "studio-client-settings.json"
    want.write_text(json.dumps({"studio": {"auto_reopen": reopen, "place_id": place,
                                           "universe_id": universe,
                                           "never_place_ids": list(never)}}), encoding="utf-8")
    return main(["workstation", "settings", "--settings", str(want), "--report-change",
                 "--force-all"])


def _place(st: dict) -> dict:
    return {k: st.get(k) for k in STUDIO_DISK_KEYS}


NEW = {"auto_reopen": True, "place_id": 7, "universe_id": 8, "never_place_ids": [9, 77]}


# ----------------------------------------------------------------------------- PUT /api/settings

def test_an_unrelated_api_save_keeps_the_place_account_setup_wrote(cfg, tmp_path):
    m, c = _client()
    assert _account_setup_place_only(tmp_path, 7, 8) == 10
    assert m.cfg["studio"]["place_id"] == 5                      # memory not reloaded
    r = c.put("/api/settings", headers=H,
              json={"settings": {"client": {"update_check_minutes": 90}}})
    assert r.status_code == 200, r.text
    disk = config.load()
    assert disk["client"]["update_check_minutes"] == 90
    assert _place(disk["studio"]) == NEW                          # not 5 / 6 / [9] again
    assert _place(m.cfg["studio"]) == NEW                         # memory follows the file
    assert disk["studio"]["title_match"] == "[SLOT-"             # other studio keys untouched
    # the reopen (which reads the file) and GET /api/settings agree with it
    assert _place(m.studio.reopen_settings()) == NEW
    assert _place(c.get("/api/settings", headers=H).json()["settings"]["studio"]) == NEW
    assert any("read again from" in e["text"] and "place_id" in e["text"] for e in m.events)


def test_the_settings_pages_whole_document_save_keeps_the_new_place(cfg, tmp_path):
    """The page's real path: GET /api/settings (the old place in it, loaded before the reseed),
    the whole document back with its rev, only another value changed."""
    m, c = _client()
    g = c.get("/api/settings", headers=H)
    assert g.status_code == 200, g.text
    doc = g.json()["settings"]
    assert doc["studio"]["place_id"] == 5
    assert _account_setup_place_only(tmp_path, 7, 8) == 10       # while the page is open
    doc["client"]["update_check_minutes"] = 45
    r = c.put("/api/settings", headers=H, json={"settings": doc, "rev": g.json()["rev"]})
    assert r.status_code == 200, r.text                           # the v0.181.350 rev still passes
    disk = config.load()
    assert disk["client"]["update_check_minutes"] == 45
    assert _place(disk["studio"]) == NEW and _place(m.cfg["studio"]) == NEW


def test_set_rojo_project_through_the_running_client_keeps_the_new_place(cfg, tmp_path):
    """`foundry-client set-rojo-project` saves through PUT /api/settings as a partial document."""
    m, c = _client()
    assert _account_setup_place_only(tmp_path, 7, 8, reopen=False) == 10
    r = c.put("/api/settings", headers=H,
              json={"settings": {"components": {"rojo": {"project": "game.project.json"}}}})
    assert r.status_code == 200, r.text
    disk = config.load()
    assert disk["components"]["rojo"]["project"] == "game.project.json"
    assert _place(disk["studio"]) == {**NEW, "auto_reopen": False}


def test_a_save_that_changes_a_place_key_keeps_its_own_value(cfg, tmp_path):
    """A key the save names with a value other than the one in memory is the save's change and
    is kept; the keys it leaves alone (or sends as memory had them) come from the file."""
    m, c = _client()
    assert _account_setup_place_only(tmp_path, 7, 8) == 10
    r = c.put("/api/settings", headers=H,
              json={"settings": {"studio": {"place_id": 11, "universe_id": 6}}})
    assert r.status_code == 200, r.text
    disk = config.load()
    # place_id 11 is this save's own; universe_id 6 is what memory held (not a change): the
    # file's 8 stays; auto_reopen and never_place_ids were not named: the file's
    assert _place(disk["studio"]) == {**NEW, "place_id": 11}
    assert _place(m.cfg["studio"]) == {**NEW, "place_id": 11}


def test_the_stale_revision_rule_still_holds(cfg, tmp_path):
    """A page loaded before another save is refused (409), and nothing is written."""
    m, c = _client()
    g = c.get("/api/settings", headers=H).json()
    assert _account_setup_place_only(tmp_path, 7, 8) == 10
    assert c.put("/api/settings", headers=H,
                 json={"settings": {"client": {"update_check_minutes": 30}}}).status_code == 200
    before = (tmp_path / "client.toml").read_bytes()
    r = c.put("/api/settings", headers=H, json={"settings": g["settings"], "rev": g["rev"]})
    assert r.status_code == 409 and r.json()["stale"] is True
    assert (tmp_path / "client.toml").read_bytes() == before
    assert _place(config.load()["studio"]) == NEW


def test_an_invalid_save_writes_nothing(cfg, tmp_path):
    """A refused save leaves account-setup's file as it is (the place is not written back)."""
    m, c = _client()
    assert _account_setup_place_only(tmp_path, 7, 8) == 10
    before = (tmp_path / "client.toml").read_bytes()
    for bad in ({"client": {"update_check_minutes": "often"}},          # check_input refuses
                {"studio": {"place_id": 11, "universe_id": -3}}):       # validate refuses
        r = c.put("/api/settings", headers=H, json={"settings": bad})
        assert r.status_code == 400, (bad, r.text)
        assert (tmp_path / "client.toml").read_bytes() == before
    assert _place(config.load()["studio"]) == NEW


def test_an_unreadable_file_saves_memory_and_says_so_once(cfg, tmp_path):
    """client.toml that does not parse: nothing is taken from it, the save writes the settings
    in memory (as before this release), and the client's log names why, once."""
    m, c = _client()
    (tmp_path / "client.toml").write_text("this is [not toml", encoding="utf-8")
    for minutes in (40, 50):
        (tmp_path / "client.toml").write_text("this is [not toml", encoding="utf-8")
        r = c.put("/api/settings", headers=H,
                  json={"settings": {"client": {"update_check_minutes": minutes}}})
        assert r.status_code == 200, r.text
    disk = config.load()
    assert disk["client"]["update_check_minutes"] == 50
    assert _place(disk["studio"])["place_id"] == 5
    notes = [e for e in m.events if "could not be read" in e["text"]]
    assert len(notes) == 1 and "settings in memory are saved" in notes[0]["text"]


# ----------------------------------------------------------------------------- the router's relay

class Router:
    """The router's side of the relay: one claim answer, the reports kept."""

    def __init__(self, actions):
        self.actions, self.reports = list(actions), []

    def __call__(self, path, body, timeout=10):
        if path.endswith("/claim"):
            acts, self.actions = self.actions, []
            return {"actions": acts}
        if "/actions/" in path:
            self.reports.append((path.split("/")[-2], body))
            return {"status": body["status"]}
        raise AssertionError(path)


def test_the_router_switching_a_component_keeps_the_new_place(cfg, tmp_path):
    m = Manager(config.load(), popen=NoProc)
    rt = Router([{"action_id": "a1", "kind": "client_service_enable",
                  "payload": {"component": "rojo", "enabled": False}}])
    r = RL.Relay(m, m.cfg, "k", source_id="client:t", post=rt, clock=lambda: 1.0,
                 log=lambda s: None)                              # the real save (config.save)
    assert _account_setup_place_only(tmp_path, 7, 8) == 10
    for a in r.claim():
        r.handle(a)
    assert rt.reports and rt.reports[0][1]["status"] == "applied", rt.reports
    disk = config.load()
    assert disk["components"]["rojo"]["enabled"] is False
    assert _place(disk["studio"]) == NEW                          # not 5 / 6 / [9] again
    assert _place(m.cfg["studio"]) == NEW
    assert _place(m.studio.reopen_settings()) == NEW


def test_the_relay_with_no_client_toml_saves_as_before(cfg, tmp_path):
    """No file on disk (removed by hand): nothing to take, the save writes memory's place."""
    m = Manager(config.load(), popen=NoProc)
    (tmp_path / "client.toml").unlink()
    rt = Router([{"action_id": "a2", "kind": "client_service_enable",
                  "payload": {"component": "rojo", "enabled": False}}])
    r = RL.Relay(m, m.cfg, "k", source_id="client:t", post=rt, clock=lambda: 1.0,
                 log=lambda s: None)
    for a in r.claim():
        r.handle(a)
    assert rt.reports[0][1]["status"] == "applied", rt.reports
    disk = config.load()
    assert disk["components"]["rojo"]["enabled"] is False
    assert _place(disk["studio"]) == {"auto_reopen": True, "place_id": 5, "universe_id": 6,
                                      "never_place_ids": [9]}
    assert not [e for e in m.events if "could not be read" in e["text"]]
