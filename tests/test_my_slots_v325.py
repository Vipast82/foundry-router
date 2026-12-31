"""v0.181.325: a user moves their own slots between their own projects and splits their agents
per project on My account (Roblox game factory plan phase 4, item 4.10, plan 8.2 and 8.3,
D29); the optional per-slot "Require a VNC password" switch, off by default (D30)."""

import inspect
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_router import my_slots as MS
from foundry_router import slot_pool as SP
from tests.test_slot_pool_v307 import _beat, _slot, _slots, _inline  # noqa: F401
from tests.as_owner import as_owner
from tests.test_isolation_v317 import COORD, H, PW, env  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


def _login(env, name="son"):
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": name, "password": PW}).status_code == 200
    csrf = {"x-foundry-csrf": c.get("/control/api/session").json()["csrf"]}
    return c, csrf


def _agents(env, assignments):
    with as_owner():
        r = env["c"].post("/admin/api/config/agent_leases", headers=H, json={
            "groups": [{"name": "local", "backends": []}, {"name": "claude", "backends": []}],
            "assignments": assignments})
    assert r.status_code == 200, r.text


# ------------------------------------------------------------------------------- my agents

def test_a_user_splits_their_own_agents_per_project(env):              # noqa: F811
    _agents(env, [{"user": "son", "group": "local", "count": 2},
                  {"project": "animaluprising", "group": "local", "count": 3}])
    c, csrf = _login(env)
    r = c.get("/auth/me/slots")
    assert r.status_code == 200, r.text
    a = r.json()["agents"]
    assert a == {"rows": [{"group": "local", "count": 2}], "shares": []}   # not AU's row
    assert r.json()["projects"] == ["sonsgame"]
    body = {"project": "sonsgame", "group": "local", "count": 1}
    assert c.post("/auth/me/agents", json=body).status_code == 403            # no CSRF
    r = c.post("/auth/me/agents", json=body, headers=csrf)
    assert r.status_code == 200, r.text
    rows = env["svc"].config_store.config.agent_leases.assignments
    assert rows[-1].by == "son"
    assert [(x.project, x.user, x.group, x.count, x.share) for x in rows] == [
        ("", "son", "local", 2, False), ("animaluprising", "", "local", 3, False),
        ("sonsgame", "", "local", 1, True)]
    # never above the user's own count, never a group he has no row in, never another's project
    for bad, code in (({**body, "count": 3}, "over_total"),
                      ({**body, "group": "claude"}, "no_row"),
                      ({**body, "project": "animaluprising"}, "not_yours"),
                      ({**body, "count": True}, "invalid"), ({**body, "count": -1}, "invalid")):
        r = c.post("/auth/me/agents", json=bad, headers=csrf)
        assert r.status_code in (400, 403, 409) and r.json()["error"]["code"] == code, (bad, r.text)
    r = c.post("/auth/me/agents", json={**body, "count": None}, headers=csrf)   # back to the row
    assert r.status_code == 200 and r.json()["agents"]["shares"] == []
    assert len(env["svc"].config_store.config.agent_leases.assignments) == 2


@as_owner()
def test_shares_go_with_a_new_owner_and_a_user_made_again(env):        # noqa: F811
    _agents(env, [{"user": "son", "group": "local", "count": 2}])
    c, csrf = _login(env)
    r = c.post("/auth/me/agents", json={"project": "sonsgame", "group": "local", "count": 1},
               headers=csrf)
    assert r.status_code == 200, r.text
    svc = env["svc"]
    # the same owner again keeps it; a new owner drops it
    assert env["c"].post("/admin/api/owners", headers=H, json={
        "kind": "project", "name": "sonsgame", "owner": "son"}).status_code == 200
    assert any(a.share for a in svc.config_store.config.agent_leases.assignments)
    assert env["c"].post("/admin/api/owners", headers=H, json={
        "kind": "project", "name": "sonsgame", "owner": "victor"}).status_code == 200
    assert not any(a.share for a in svc.config_store.config.agent_leases.assignments)
    from foundry_router import owners as O
    svc.config_store.save(lambda raw: raw["agent_leases"]["assignments"].append(
        {"project": "x", "group": "local", "count": 1, "share": True, "by": "kid"}))
    assert any("agent share" in g for g in O.forget(svc, "kid"))
    assert not any(a.share for a in svc.config_store.config.agent_leases.assignments)


def test_the_first_admin_has_no_unowned_projects_here(env):           # noqa: F811
    c, csrf = _login(env, "victor")
    r = c.get("/auth/me/slots")
    assert r.status_code == 200 and r.json()["projects"] == []         # AU is nobody's by name


def test_an_admins_row_for_the_project_stays_the_admins(env):          # noqa: F811
    _agents(env, [{"user": "son", "group": "local", "count": 4},
                  {"project": "sonsgame", "group": "local", "count": 0}])
    c, csrf = _login(env)
    for count in (1, None):
        r = c.post("/auth/me/agents", json={"project": "sonsgame", "group": "local",
                                            "count": count}, headers=csrf)
        assert r.status_code == 409 and r.json()["error"]["code"] == "admin_row", r.text
    assert c.get("/auth/me/slots").json()["agents"]["shares"] == [
        {"project": "sonsgame", "group": "local", "count": 0, "admin": True}]


def test_a_share_counts_only_inside_its_owners_row():
    from foundry_router import agent_leases as AL
    from foundry_router.config import AgentLeasesConfig
    share = {"project": "p", "group": "claude", "count": 2, "share": True, "by": "son"}
    cfg = AgentLeasesConfig.model_validate({"groups": [{"name": "claude"}],
                                            "assignments": [share]})
    assert AL.rows_for(cfg, "p", "claude", "son") == [] and not AL.open_in(cfg, "p", "claude",
                                                                            "son")
    cfg = AgentLeasesConfig.model_validate({"groups": [{"name": "claude"}], "assignments": [
        share, {"user": "son", "group": "claude", "count": 1}]})
    assert len(AL.rows_for(cfg, "p", "claude", "son")) == 2
    assert AL.rows_for(cfg, "p", "claude", "bob") == []          # a new owner with no row
    cfg = AgentLeasesConfig.model_validate({"groups": [{"name": "claude"}], "assignments": [
        {**share, "count": 0}, {"user": "bob", "group": "claude", "count": 1}]})
    assert AL.open_in(cfg, "p", "claude", "bob")      # son's 0 share never closes bob's project
    # an admin's project row still stands on its own
    cfg = AgentLeasesConfig.model_validate({"groups": [{"name": "claude"}], "assignments": [
        {"project": "p", "group": "claude", "count": 1}]})
    assert AL.open_in(cfg, "p", "claude", "son")
    for bad in ({"user": "son", "group": "claude", "count": 1, "share": True, "by": "son"},
                {"project": "p", "group": "claude", "count": 1, "share": True}):
        with pytest.raises(Exception, match="a share is a project's row"):
            AgentLeasesConfig.model_validate({"groups": [{"name": "claude"}],
                                              "assignments": [bad]})
    from foundry_router import agent_guard
    assert 'a.project and not getattr(a, "share", False)' in inspect.getsource(
        agent_guard.user_closed)
    idx = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "if (a.share && a.project) { o.share = true; o.by = a.by; }" in idx
    assert "a.share = false;   // the admin's row now" in idx


def test_the_routes_need_a_users_session(env, app):                    # noqa: F811
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.get("/auth/me/slots").status_code == 401
    assert c.get("/auth/me/slots", headers=H).status_code == 401              # a key: no account
    from foundry_router import route_classes
    for p in ("/auth/me/slots", "/auth/me/slots/{name}/assign", "/auth/me/agents"):
        assert p in route_classes.OWN, p


# --------------------------------------------------------------------------------- my slots

@pytest.fixture
def son(app, client, monkeypatch):
    """The slot fixture with son as the owner of both games (users on), signed in as son."""
    svc = _slot(app, client)
    for name, role in (("victor", "admin"), ("son", "user")):
        assert client.post("/admin/api/users", json={"name": name, "role": role,
                                                     "password": PW}).status_code == 200
    from foundry_router import owners as O
    monkeypatch.setattr(O, "users_on", lambda svc: True)
    monkeypatch.setattr(MS, "_own_projects", lambda svc, u: ["animaluprising", "crashmageddon"]
                        if u == "son" else [])
    real = O.project_owner
    monkeypatch.setattr(O, "project_owner", lambda svc, p, _cache=None: "son"
                        if p in ("animaluprising", "crashmageddon") else real(svc, p))
    monkeypatch.setattr(MS, "_me", lambda request, write=False: {"user": "son", "role": "user"})
    return svc


def test_a_user_moves_a_slot_between_their_own_projects(son, client):
    svc = son
    r = client.get("/auth/me/slots")
    assert r.json()["move_to"] == ["animaluprising", "crashmageddon"]
    assert r.status_code == 200, r.text
    assert [(x["slot"], x["project"]) for x in r.json()["slots"]] == [("slot-2", "animaluprising")]
    _beat(svc, "crashmageddon", sid="coordinator:b")
    r = client.post("/auth/me/slots/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "releasing"
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    assert a["actor"] == "user:son"
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    assert svc.machines.get("slot-2")["project"] == "crashmageddon"
    s = _slots(svc, "crashmageddon")["slot-2"]
    assert not {"signin_id", "signin_owner", "roblox_user"} & set(s)      # one user: no sign-in


def test_a_user_never_moves_a_slot_to_another_users_project(son, client, monkeypatch):
    from foundry_router import owners as O
    real = O.project_owner
    monkeypatch.setattr(MS, "_own_projects", lambda svc, u: ["animaluprising"])
    r = client.post("/auth/me/slots/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_yours"
    r = client.post("/auth/me/slots/nope/assign", json={"project": "animaluprising"})
    assert r.status_code == 404
    assert svc_project(son) == "animaluprising"


def test_a_users_move_never_lands_in_a_project_that_changed_hands(son, client, monkeypatch):
    svc = son
    _beat(svc, "crashmageddon", sid="coordinator:b")
    r = client.post("/auth/me/slots/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 200, r.text
    # while the old project's coordinator lets it go, an owner change is refused
    assert "is moving slot slot-2 to or from" in SP.owner_change_refusal(svc, "project", "crashmageddon",
                                                              "victor")
    from foundry_router import owners as O
    real = O.project_owner
    monkeypatch.setattr(O, "project_owner", lambda svc, p, _cache=None: "victor"
                        if p == "crashmageddon" else real(svc, p))
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    assert svc_project(svc) == "animaluprising"
    mv = SP.moves(svc.machines.db, "slot-2", 1)[0]
    assert mv["state"] == "failed" and "no longer son's" in mv["detail"]


def svc_project(svc):
    return svc.machines.get("slot-2")["project"]


def test_a_slot_waiting_for_its_signin_does_not_move(son, client):
    son.machines.db.execute("UPDATE machines SET roblox_owner='son', signin_id='abc' "
                            "WHERE name='slot-2'")
    r = client.post("/auth/me/slots/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin"
    assert svc_project(son) == "animaluprising"


# ------------------------------------------------------------------------- VNC password switch

def test_the_vnc_password_switch_is_off_by_default_and_saved(app, client):
    svc = _slot(app, client)
    from foundry_router import machines as M
    from foundry_router.secrets_api import slot_settings
    m = svc.machines.get("slot-2")
    v = M._vnc_view(svc, m, slot_settings(svc, "animaluprising", "slot-2"))
    assert v["required"] is False and v["url"] == "http://192.168.0.52:6080/"
    _beat(svc, "animaluprising")                       # an older coordinator: refused
    r = client.post("/admin/api/machines/slot-2/host", json={"vnc_password": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "old_coordinator", r.text
    svc.control.heartbeat({"source": {"id": "coordinator:ws", "kind": "coordinator",
                                      "version": "0.181.325"}, "contract": "foundry.cc.v1",
                           "coordinator_version": "0.181.325", "features": ["slot_pool"],
                           "projects": ["animaluprising"]}, {"client_id": "coord", "projects": []})
    r = client.post("/admin/api/machines/slot-2/host", json={"vnc_password": True})
    assert r.status_code == 200, r.text
    # the url stays: the host applies the switch only when its installer runs again
    assert r.json()["vnc"]["required"] is True and r.json()["vnc"]["url"]
    assert _slots(svc, "animaluprising")["slot-2"]["vnc_password"] is True
    from foundry_automation.schema import SLOT_FIELDS
    f = next(x for x in SLOT_FIELDS if x[0] == "vnc_password")
    assert f[1] == "bool" and f[2] is False
    assert "vnc_password" in M.HOST_KEYS
    r = client.post("/admin/api/machines/slot-2/host", json={"vnc_password": False})
    assert r.status_code == 200, r.text
    assert "vnc_password" not in _slots(svc, "animaluprising")["slot-2"]   # taken out again


def test_the_slot_host_closes_the_desktop_without_a_required_password():
    ep = (ROOT / "contrib" / "studio-slot" / "entrypoint.sh").read_text(encoding="utf-8")
    assert 'if [ "${SLOT_VNC_REQUIRED:-0}" = 1 ]; then' in ep and "NOVNC_CLOSED=1" in ep
    assert 'if [ "${NOVNC_CLOSED:-0}" = 1 ]; then' in ep
    sh = (ROOT / "contrib" / "studio-slot" / "proxmox" / "setup-host.sh").read_text(encoding="utf-8")
    assert 'echo "SLOT_VNC_REQUIRED=$VNC_REQUIRED"' in sh and '"$(py get vnc.required)" = True' in sh
    dc = (ROOT / "contrib" / "studio-slot" / "proxmox" / "docker-compose.yml").read_text(
        encoding="utf-8")
    assert 'SLOT_VNC_REQUIRED: "${SLOT_VNC_REQUIRED:-0}"' in dc
    for f in (ROOT / "contrib" / "studio-slot" / "entrypoint.sh",
              ROOT / "contrib" / "studio-slot" / "proxmox" / "setup-host.sh"):
        r = subprocess.run(["bash", "-n", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_the_pages():
    acc = (ROOT / "foundry_router" / "ui" / "static" / "account.html").read_text(encoding="utf-8")
    assert '"/auth/me/slots"' in acc and "/auth/me/slots/${encodeURIComponent(b.dataset.smove)}/assign" in acc
    assert 'call("/auth/me/agents"' in acc and 'id="h-slots"' in acc and 'id="h-agents"' in acc
    idx = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="mv-vncpw"' in idx and '{vnc_password: $("#mv-vncpw", body).checked}' in idx
    ctl = (ROOT / "foundry_router" / "ui" / "static" / "control.html").read_text(encoding="utf-8")
    assert "(it.signin || {}).password_missing" in ctl
    from foundry_router import main
    assert "my_slots_router" in inspect.getsource(main)
