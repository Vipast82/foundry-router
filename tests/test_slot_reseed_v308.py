"""v0.181.308: after a move the router asks the new project's coordinator to reseed the slot
(slot_assigned reseed: true), keeps the coordinator's slot_pool heartbeat, and Access →
Machines shows the reseed and the slot doctor's answer."""

from pathlib import Path

import pytest

from foundry_automation import document as D
from foundry_router import slot_pool as SP

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _inline(monkeypatch):
    monkeypatch.setattr(SP, "RUN_INLINE", True)


def _deploy(app, project, roblox=None):
    d = D.empty(project)
    d["settings"]["roles"] = {"implementer": "Foundry-Kilo-Local"}
    if roblox:
        d["settings"]["roblox"] = roblox
    app.state.services.automation._append(project, d, "test", "", "test")


def _slot(app, client):
    _deploy(app, "animaluprising")
    _deploy(app, "crashmageddon", {"test_place_id": 333, "test_universe_id": 444})
    r = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "animaluprising", "slot": "slot-2", "ip": "192.168.0.52",
        "place_link": "roblox-studio:1+launchmode:edit+task:EditPlace+placeId:111+universeId:222"})
    assert r.status_code == 200, r.text
    return app.state.services


def _beat(svc, project, slot_pool=None, sid="coordinator:ws"):
    body = {"source": {"id": sid, "kind": "coordinator", "version": "0.181.308"},
            "contract": "foundry.cc.v1", "coordinator_version": "0.181.308",
            "features": ["slot_pool"], "projects": [project]}
    if slot_pool is not None:
        body["slot_pool"] = slot_pool
    svc.control.heartbeat(body, {"client_id": "coord", "projects": []})


def test_a_real_move_asks_for_a_reseed_and_a_give_back_does_not(app, client):
    svc = _slot(app, client)
    client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    _beat(svc, "crashmageddon", sid="coordinator:ws2")
    got = [x for x in svc.control.claim("coordinator:ws2", ["crashmageddon"], [])
           if x["kind"] == "slot_assigned"]
    assert got and got[0]["payload"] == {"slot": "slot-2", "from": "animaluprising",
                                         "reseed": True}


def test_access_machines_shows_the_reseed_from_the_heartbeat(app, client):
    svc = _slot(app, client)
    row = next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
               if x["name"] == "slot-2")
    assert row["ready"] is None
    _beat(svc, "animaluprising", {"animaluprising": {"slot-2": {
        "state": "error", "detail": "slot doctor: http: HTTP requests are off", "ts": 1,
        "step": "doctor", "doctor": ["ok container: up", "FAIL http: HTTP requests are off"]}}})
    row = next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
               if x["name"] == "slot-2")
    assert row["ready"]["state"] == "error"
    assert row["ready"]["doctor"][-1] == "FAIL http: HTTP requests are off"
    # another project's entry for the same slot id is not this slot's
    _beat(svc, "animaluprising", {"crashmageddon": {"slot-2": {"state": "ready"}}})
    row = next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
               if x["name"] == "slot-2")
    assert row["ready"] is None


def test_the_heartbeat_keeps_slot_pool():
    import inspect
    from foundry_router import control_center as CC
    src = inspect.getsource(CC.ControlCenter.heartbeat)
    assert '"orders", "watch_log", "board", "slot_pool"' in src     # v0.181.327 adds studio_edits after it


def test_the_machines_page_draws_the_reseed_and_the_doctor():
    html = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    for needle in ("p.ready", "slot doctor", "reseed failed", "ready for ${m.project}",
                   "esc((r.doctor || []).join", "data-mc-reseed=", "data-mc-reseed-accept=",
                   "/reseed`"):
        assert needle in html, needle


def test_a_slot_with_its_own_folder_keeps_its_mirror_there(app, client):
    svc = _slot(app, client)
    svc.automation.put_slot("animaluprising", "slot-2", {
        **svc.automation.deployed("animaluprising")["doc"]["settings"]["slots"]["slot-2"],
        "foundry_host_dir": "/srv/studio-slot/slot-2/foundry",
        "foundry_push_url": "ssh://studio@192.168.0.52/srv/studio-slot/slot-2/foundry.git"},
        "test")
    m = svc.machines.get("slot-2")
    from foundry_router.secrets_api import slot_settings
    new = SP.settings_for(svc, m, slot_settings(svc, "animaluprising", "slot-2"), "crashmageddon")
    assert new["au_push_url"].endswith("/srv/studio-slot/slot-2/crashmageddon.git")
    assert new["foundry_host_dir"] == "/srv/studio-slot/slot-2/foundry"


def test_check_again_and_use_anyway_send_an_order(app, client):
    svc = _slot(app, client)
    r = client.post("/admin/api/machines/slot-2/reseed", json={})
    assert r.status_code == 409 and r.json()["error"]["code"] == "offline"
    _beat(svc, "animaluprising")
    r = client.post("/admin/api/machines/slot-2/reseed", json={})
    assert r.status_code == 200 and r.json()["state"] == "retrying"
    r = client.post("/admin/api/machines/slot-2/reseed", json={"accept": True})
    assert r.status_code == 200 and r.json()["state"] == "accepted"
    got = [x["payload"] for x in svc.control.claim("coordinator:ws", ["animaluprising"], [])
           if x["kind"] == "slot_assigned"]
    assert {"slot": "slot-2", "retry": True} in got and {"slot": "slot-2", "accept": True} in got


def test_the_readiness_takes_the_newest_entry(app, client):
    svc = _slot(app, client)
    _beat(svc, "animaluprising", {"animaluprising": {"slot-2": {"state": "error", "ts": 5}}},
          sid="coordinator:a")
    _beat(svc, "animaluprising", {"animaluprising": {"slot-2": {"state": "ready", "ts": 9}}},
          sid="coordinator:b")
    assert SP.readiness(svc, "animaluprising", "slot-2")["state"] == "ready"
