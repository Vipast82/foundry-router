"""v0.181.324: slots given to users, one Roblox account per user (Roblox game factory plan phase
4, item 4.9, plan 8.2, D23). The router keeps a slot's Roblox sign-in on its machine row and,
while one is pending, in the slot's settings (signin_id, signin_owner, roblox_user): a move to
another user's project, or a new owner of its project, signs the slot out and the doctor
checks the new owner's account before the slot is used (`needs_signin` until it matches). Only
an admin's coordinator confirms it or shows the desktop; the Inbox shows the owner the sign-in
item with Check again; Use anyway cannot skip it. A move inside one user is as before."""

import inspect
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from foundry_coordinator import slot_pool as CSP
from foundry_coordinator import slotkeep as SK
from foundry_router import slot_pool as SP
from tests.test_slot_pool_v307 import _beat, _slot, _slots, _inline  # noqa: F401
from tests.coordinator.test_slot_reseed_v308 import REMOTE, _c, _runner
from tests.test_isolation_v317 import COORD, PW, env  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "contrib" / "studio-slot" / "proxmox" / "foundry-slot.sh"
SIGNIN = ("slot_pool", "slot_signin")


def _users(client, son_rid=4242):
    for name, role, rid in (("victor", "admin", None), ("son", "user", son_rid)):
        body = {"name": name, "role": role, "password": PW}
        if rid:
            body["roblox_user_id"] = rid
        r = client.post("/admin/api/users", json=body)
        assert r.status_code == 200, r.text


@pytest.fixture
def users_on(monkeypatch):
    from foundry_router import owners as O
    monkeypatch.setattr(O, "users_on", lambda svc: True)


def _to_son(client, project="crashmageddon"):
    r = client.post("/admin/api/owners", json={"kind": "project", "name": project,
                                               "owner": "son"})
    assert r.status_code == 200, r.text
    return r.json()


def _move(svc, client, to="crashmageddon", b_features=SIGNIN):
    _beat(svc, to, features=b_features, sid="coordinator:b")
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": to})
    assert r.status_code == 200, r.text
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    return svc.control.claim("coordinator:b", [to], [])


def _ready_beat(svc, project, rec, sid="coordinator:b"):
    svc.control.heartbeat({
        "source": {"id": sid, "kind": "coordinator", "version": "0.181.324"},
        "contract": "foundry.cc.v1", "coordinator_version": "0.181.324",
        "features": list(SIGNIN), "projects": [project],
        "slot_pool": {project: {"slot-2": {"ts": 1.0, **rec}}}},
        {"client_id": "coord", "projects": []})


def _key(svc, name="slot-2"):
    return next(c for c in svc.config_store.config.clients if c.name == name)


# ------------------------------------------------------------------------- router: the move

def test_a_move_to_another_users_project_carries_the_signin(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    acts = _move(svc, client)
    # the order carries the sign-in (the coordinator applies settings late), and so do the
    # settings (an order lost is started from them)
    assert [a["kind"] for a in acts] == ["slot_assigned"]
    s = _slots(svc, "crashmageddon")["slot-2"]
    assert s["signin_owner"] == "son" and s["roblox_user"] == 4242 and len(s["signin_id"]) == 16
    assert acts[0]["payload"] == {"slot": "slot-2", "from": "animaluprising", "reseed": True,
                                  "signin_id": s["signin_id"], "owner": "son",
                                  "roblox_user": 4242}
    m = svc.machines.get("slot-2")
    assert m["roblox_owner"] == "son" and m["signin_id"] == s["signin_id"] and SP.pending(m)
    row = next(x for x in client.get("/admin/api/slot-pool").json()["slots"]
               if x["name"] == "slot-2")
    assert "son signs in to Roblox" in row["last_move"]["detail"]
    assert row["signin"] == {"owner": "son", "pending": True}
    from foundry_router.owners import machine_owner
    assert machine_owner(svc, m) == "son"
    # the slot's key is son's now, so it never reads the shared secret group
    assert _key(svc).owner == "son" and _key(svc).projects == ["crashmageddon"]


def test_a_move_inside_one_user_is_as_before(app, client):
    svc = _slot(app, client)
    _users(client)
    acts = _move(svc, client, b_features=("slot_pool",))   # an older coordinator is fine here
    assert acts[0]["payload"] == {"slot": "slot-2", "from": "animaluprising", "reseed": True}
    s = _slots(svc, "crashmageddon")["slot-2"]
    assert not {"signin_id", "signin_owner", "roblox_user"} & set(s)
    assert not SP.pending(svc.machines.get("slot-2"))
    assert not getattr(_key(svc), "owner", "")


def test_admins_count_as_one_account(app, client):
    svc = _slot(app, client)
    _users(client)
    r = client.post("/admin/api/users", json={"name": "mum", "role": "admin", "password": PW})
    assert r.status_code == 200, r.text
    assert SP.account(svc, "victor") == SP.account(svc, "mum") == SP.account(svc, "") == SP.ADMINS
    assert SP.account(svc, "son") == "son"
    r = client.post("/admin/api/owners", json={"kind": "project", "name": "crashmageddon",
                                               "owner": "mum"})
    assert r.status_code == 200, r.text
    acts = _move(svc, client, b_features=("slot_pool",))
    assert "signin_id" not in acts[0]["payload"]


@pytest.mark.parametrize("features, online, want", [
    (("slot_pool",), True, "older than v0.181.324"),
    (SIGNIN, False, "must be online"),
])
def test_a_move_to_another_user_needs_a_coordinator_that_signs_out(app, client, users_on,
                                                                   features, online, want):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    if online:
        _beat(svc, "crashmageddon", features=features, sid="coordinator:b")
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin"
    assert want in r.json()["error"]["message"]
    assert svc.machines.get("slot-2")["project"] == "animaluprising"


def test_a_slot_goes_to_a_user_only_while_users_are_on(app, client):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _beat(svc, "crashmageddon", features=SIGNIN, sid="coordinator:b")
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 409 and "turn users on first" in r.json()["error"]["message"]


def test_a_slot_with_lanes_or_on_windows_does_not_change_users(app, client, users_on,
                                                               monkeypatch):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _beat(svc, "crashmageddon", features=SIGNIN, sid="coordinator:b")
    svc.automation.put_slot("animaluprising", "slot-2", {"lanes": True}, "test")
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 409 and "has lanes" in r.json()["error"]["message"]
    svc.automation.put_slot("animaluprising", "slot-2", {"lanes": False}, "test")
    from foundry_router import lane_keys

    def boom(*a):
        raise RuntimeError("cannot read")
    with monkeypatch.context() as m:
        m.setattr(lane_keys, "key_names", boom)                      # cannot tell: lanes
        r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
        assert r.status_code == 409 and "has lanes" in r.json()["error"]["message"]
    from foundry_router import owners as O
    monkeypatch.setattr(O, "users_on", lambda svc: True)
    svc.automation.put_slot("animaluprising", "slot-2", {"os": "windows"}, "test")
    svc.machines.db.execute("UPDATE machines SET os='windows' WHERE name='slot-2'")
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    # v0.181.354 (D62): a Windows slot changes users only when Foundry can reset it (here it
    # runs no Studio gate: tests/test_windows_studio_reset_d61_v348.py and
    # tests/test_router_d62b_v354.py)
    assert r.status_code == 409 and "runs no Studio gate" in r.json()["error"]["message"], r.text


def test_a_failed_owner_read_never_moves_the_slot(app, client, monkeypatch):
    svc = _slot(app, client)
    from foundry_router import owners as O

    def boom(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(O, "project_owner", boom)
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 503
    assert svc.machines.get("slot-2")["project"] == "animaluprising"


def test_an_owner_change_never_puts_a_slot_under_another_users_account(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    _move(svc, client)                                 # victor -> victor: no sign-in
    r = client.post("/admin/api/owners", json={"kind": "project", "name": "crashmageddon",
                                               "owner": "son"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin", r.text
    assert "Assign to" in r.json()["error"]["message"]
    r = client.post("/admin/api/owners", json={"kind": "machine", "name": "slot-2",
                                               "owner": "son"})
    assert r.status_code == 409, r.text
    from foundry_router.owners import project_owner
    assert project_owner(svc, "crashmageddon") != "son"
    # a project with no slot changes owner as before; so does the slot's own owner to an admin
    assert client.post("/admin/api/owners", json={"kind": "project", "name": "animaluprising",
                                                  "owner": "son"}).status_code == 200
    assert client.post("/admin/api/owners", json={"kind": "machine", "name": "slot-2",
                                                  "owner": "victor"}).status_code == 200


def test_a_free_slot_remembers_whose_session_it_holds(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    svc.machines.db.execute("UPDATE machines SET project='' WHERE name='slot-2'")
    assert client.post("/admin/api/owners", json={"kind": "machine", "name": "slot-2",
                                                  "owner": "son"}).status_code == 200
    m = svc.machines.get("slot-2")
    assert m["roblox_owner"] and SP.account(svc, m["roblox_owner"]) == SP.ADMINS
    assert SP.needs_signin(svc, m, "son")


def test_a_user_made_again_inherits_no_slot_session(app, client):
    svc = _slot(app, client)
    _users(client)
    svc.machines.db.execute("UPDATE machines SET roblox_owner='son' WHERE name='slot-2'")
    from foundry_router import owners as O
    O.forget(svc, "son")
    assert svc.machines.get("slot-2")["roblox_owner"] == SP.GONE
    assert SP.needs_signin(svc, svc.machines.get("slot-2"), "son")


def test_adding_a_slot_again_for_another_project_is_refused(app, client):
    svc = _slot(app, client)
    r = client.post("/admin/api/machines", json={
        "kind": "slot", "project": "crashmageddon", "slot": "slot-2", "ip": "192.168.0.52"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "use_assign", r.text
    assert svc.machines.get("slot-2")["project"] == "animaluprising"


def test_only_an_admins_coordinator_confirms_or_reopens_the_signin(app, client, users_on,
                                                                   monkeypatch):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _move(svc, client)
    sid = svc.machines.get("slot-2")["signin_id"]
    done = {"state": "ready", "signin_id": sid, "signed_out": sid}
    real = svc.control.sources
    monkeypatch.setattr(svc.control, "sources", lambda p: [
        {"kind": "coordinator", "fresh": True, "source_id": "sons",
         "detail": {"user_key": True, "slot_pool": {"crashmageddon": {"slot-2": {**done,
                                                                                 "ts": 9e9}}}}}])
    assert SP.pending(SP.sync(svc, svc.machines.get("slot-2")))      # a user's report: no
    monkeypatch.setattr(svc.control, "sources", real)
    _ready_beat(svc, "crashmageddon", {**done, "signed_out": "other"})
    assert SP.pending(SP.sync(svc, svc.machines.get("slot-2")))      # not signed out for it
    _ready_beat(svc, "crashmageddon", done)
    m = SP.sync(svc, svc.machines.get("slot-2"))
    assert not SP.pending(m) and m["signin_ok"] == sid
    assert not SP.needs_signin(svc, m, "son")       # another of son's projects: no new sign-in
    # a reseed that keeps the sign-in does not reopen it
    _ready_beat(svc, "crashmageddon", {**done, "state": "reseeding"})
    assert not SP.pending(SP.sync(svc, svc.machines.get("slot-2")))
    # the coordinator lost its record (it signs the slot out again): pending again
    _ready_beat(svc, "crashmageddon", {"state": "waiting", "signin_id": sid, "signed_out": ""})
    assert SP.pending(SP.sync(svc, svc.machines.get("slot-2")))


def test_use_anyway_is_refused_and_check_again_sends_the_owners_id(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _move(svc, client)
    sid = svc.machines.get("slot-2")["signin_id"]
    r = client.post("/admin/api/machines/slot-2/reseed", json={"accept": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin"
    from foundry_router import users as U
    svc.db.execute("UPDATE users SET roblox_user_id=777 WHERE name='son'")
    U.store_svc(svc)
    r = client.post("/admin/api/machines/slot-2/reseed", json={})
    assert r.status_code == 200, r.text
    acts = svc.control.claim("coordinator:b", ["crashmageddon"], [])
    assert acts[-1]["payload"] == {"slot": "slot-2", "retry": True, "signin_id": sid,
                                   "owner": "son", "roblox_user": 777}
    assert _slots(svc, "crashmageddon")["slot-2"]["roblox_user"] == 777   # the settings too


def test_a_failed_move_puts_the_rows_signin_back(app, client, users_on, monkeypatch):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    real = svc.automation.put_slot

    def refuse(project, slot, settings, actor, note=""):
        if project == "crashmageddon" and settings:
            raise RuntimeError("settings refused")
        return real(project, slot, settings, actor, note=note)
    monkeypatch.setattr(svc.automation, "put_slot", refuse)
    _beat(svc, "crashmageddon", features=SIGNIN, sid="coordinator:b")
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 200, r.text
    _beat(svc, "animaluprising")
    a = svc.control.claim("coordinator:ws", ["animaluprising"], [])[0]
    svc.control.report(a["action_id"], "coordinator:ws", "applied", "released", {})
    m = svc.machines.get("slot-2")
    assert m["project"] == "animaluprising" and not m["signin_id"] and not m["roblox_owner"]


def test_a_role_change_never_moves_a_slots_account(app, client):
    svc = _slot(app, client)
    _users(client)
    r = client.post("/admin/api/users", json={"name": "alice", "role": "admin", "password": PW})
    assert r.status_code == 200, r.text
    assert client.post("/admin/api/owners", json={"kind": "project", "name": "crashmageddon",
                                                  "owner": "alice"}).status_code == 200
    _move(svc, client, b_features=("slot_pool",))      # admins: no sign-in
    r = client.post("/admin/api/users", json={"name": "alice", "role": "user"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "signin", r.text
    from foundry_router import owners as O
    O.clear_cache()
    assert SP.account(svc, "alice") == SP.ADMINS
    # a user with no slot changes role as before
    assert client.post("/admin/api/users", json={"name": "son", "role": "admin"}).status_code \
        == 200


def test_a_slots_key_follows_its_projects_owner(app, client, users_on):
    svc = _slot(app, client)
    _users(client)
    r = client.post("/admin/api/owners", json={"kind": "client", "name": "slot-2",
                                               "owner": "son"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "slot_key", r.text
    from foundry_router import machines as MA
    m = svc.machines.get("slot-2")
    assert MA._slot_key_owner(svc, m) == ""
    svc.machines.db.execute("UPDATE machines SET project='sonsgame' WHERE name='slot-2'")
    from foundry_router import owners as O
    monkeypatch_owner = O.project_owner
    try:
        O.project_owner = lambda svc, p, _cache=None: "son" if p == "sonsgame" else \
            monkeypatch_owner(svc, p)
        assert MA._slot_key_owner(svc, svc.machines.get("slot-2")) == "son"
        O.users_on = lambda svc: False
        with pytest.raises(MA.MachineError, match="turn users on first"):
            MA._slot_key_owner(svc, svc.machines.get("slot-2"))
    finally:
        O.project_owner = monkeypatch_owner
    import inspect as _i
    src = _i.getsource(MA)
    assert '_slot_key_owner(svc, seen)       # v0.181.324: before the code is spent' in src
    assert '**({"owner": key_owner} if key_owner else {}),' in src
    assert src.count('"use_assign"') == 2               # add again, a workstation's Studio


def test_a_users_coordinator_never_takes_the_slot_orders(app, client):
    svc = _slot(app, client)
    r = client.post("/admin/api/machines/slot-2/assign", json={"project": "crashmageddon"})
    assert r.status_code == 200, r.text
    _beat(svc, "animaluprising", sid="sons")
    from foundry_router.control_center import SLOT_POOL_ACTIONS
    assert svc.control.claim("sons", ["animaluprising"], [], exclude=SLOT_POOL_ACTIONS) == []
    # one that answered anyway (from a user's key) is taken as a failure: the slot stays
    a = svc.control.claim("sons", ["animaluprising"], [])[0]
    real = svc.control.sources
    svc.control.sources = lambda p: [{"source_id": "sons", "detail": {"user_key": True}}]
    try:
        svc.control.report(a["action_id"], "sons", "applied", "released", {})
    finally:
        svc.control.sources = real
    assert svc.machines.get("slot-2")["project"] == "animaluprising"
    from foundry_router import control_api
    src = inspect.getsource(control_api.control_claim)
    assert "exclude=SLOT_POOL_ACTIONS if c.get(\"owner_limited\")" in src
    assert "a[\"kind\"] in SLOT_POOL_ACTIONS" in inspect.getsource(control_api.control_status)


def test_signins_show_the_desktop_only_after_an_admins_coordinator_signed_out(app, client,
                                                                             users_on):
    svc = _slot(app, client)
    _users(client)
    _to_son(client)
    _move(svc, client)
    sid = svc.machines.get("slot-2")["signin_id"]
    out = SP.signins(svc, ["crashmageddon"])
    assert [x["name"] for x in out] == ["slot-2"]
    assert out[0]["state"] == "waiting" and out[0]["desktop"] == "" and not out[0]["signed_out"]
    _ready_beat(svc, "crashmageddon", {"state": "needs_signin", "signin_id": sid,
                                       "signed_out": sid, "detail": "needs son's sign-in",
                                       "doctor": ["FAIL account: user 99 /srv/x"]})
    out = SP.signins(svc, ["crashmageddon"])
    assert out[0]["signed_out"] and out[0]["desktop"] == "http://192.168.0.52:6080/"
    assert out[0]["owner"] == "son" and out[0]["state"] == "needs_signin" and out[0]["doctor"]
    user = SP.signins(svc, ["crashmageddon"], False)[0]             # a user: no host output
    assert user["doctor"] == [] and "your own account" in user["detail"]
    assert SP.signins(svc, ["animaluprising"]) == []
    assert [x["name"] for x in SP.signins(svc, [])] == ["slot-2"]        # an admin sees all


def test_the_inbox_and_check_again_for_the_projects_owner(env):        # noqa: F811
    svc = env["svc"]
    for name, project, ip in (("slot-s", "sonsgame", "61"), ("slot-v", "animaluprising", "62")):
        svc.machines.add(name, "slot", project, name, "", f"studio@192.168.0.{ip}", "ops")
    svc.machines.db.execute("UPDATE machines SET roblox_owner='son', signin_id='abc' "
                            "WHERE name='slot-s'")
    svc.machines.db.execute("UPDATE machines SET roblox_owner='victor', signin_id='def' "
                            "WHERE name='slot-v'")
    c0 = TestClient(env["peer"], base_url="https://testserver")
    hb = {"contract": "foundry.cc.v1", "source": {"id": "coordinator:ws", "kind": "coordinator"},
          "projects": ["animaluprising", "sonsgame"], "features": list(SIGNIN)}
    assert c0.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=hb).status_code == 200
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": "son", "password": PW}).status_code == 200
    csrf = {"x-foundry-csrf": c.get("/control/api/session").json()["csrf"]}
    r = c.get("/control/api/inbox")
    assert r.status_code == 200, r.text
    assert [x["name"] for x in r.json()["signins"]] == ["slot-s"]        # only his project's
    assert r.json()["signins"][0]["doctor"] == []
    assert c.post("/control/api/slots/slot-s/check", json={}).status_code == 403   # no CSRF
    assert c.post("/control/api/slots/slot-v/check", json={}, headers=csrf).status_code == 404
    r = c.post("/control/api/slots/slot-s/check", json={}, headers=csrf)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "retrying"
    svc.machines.db.execute("UPDATE machines SET signin_ok='abc' WHERE name='slot-s'")
    r = c.post("/control/api/slots/slot-s/check", json={}, headers=csrf)
    assert r.status_code == 409 and r.json()["code"] == "no_signin"     # only a pending one


def test_the_pages_and_hooks():
    html = (ROOT / "foundry_router" / "ui" / "static" / "control.html").read_text(encoding="utf-8")
    assert 'kind: "signin"' in html and '"slots/" + encodeURIComponent(it.signin.name) + "/check"' in html
    assert "signins: (S.inboxData && S.inboxData.signins) || []" in html
    assert 'rel="noopener noreferrer"' in html and "/^https?:\\/\\//i.test(u)" in html
    idx = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "needs_signin: `needs ${r.owner" in idx and "!p.signin &&" in idx
    from foundry_router import control_api, owners
    assert "signins" in inspect.getsource(control_api.inbox)
    assert "SP.owner_change_refusal(svc, kind, name, owner)" in inspect.getsource(
        owners._set_owner)
    assert "with _MOVE_LOCK, U.store_svc(svc)._wlock" in inspect.getsource(owners.set_owner)
    from foundry_automation.schema import SLOT_FIELDS
    assert {"signin_id", "signin_owner", "roblox_user"} <= {k for k, *_ in SLOT_FIELDS}
    from foundry_coordinator import control as C
    assert "SP.SIGNIN_FEATURE" in inspect.getsource(C.ControlChannel._beat)
    assert "signin=p if p.get(\"signin_id\") else None" in inspect.getsource(
        C.ControlChannel._slot_action)
    from foundry_coordinator import studio_calls
    assert "SP.account_block(self.c.store, main.id" in inspect.getsource(
        studio_calls.StudioCalls._start)


# ------------------------------------------------------------------- coordinator: the reseed

SIGNIN_CFG = {"signin_id": "abc123", "signin_owner": "son", "roblox_user": 4242}


def test_the_settings_start_the_signin_and_block_the_slot(monkeypatch):
    c, P = _c({**REMOTE, **SIGNIN_CFG})
    assert "needs son's Roblox sign-in" in CSP.blocked(c.store, "crash", "slot-2", P.profile)
    from foundry_coordinator import slotfill
    assert slotfill.free_slots(c, P) == []
    started = []
    CSP.tick(c, P, start=lambda fn, args: started.append(args))
    st = CSP.reseeds(c.store, "crash")["slot-2"]
    assert st["signin_id"] == "abc123" and st["signout"] is True and st["roblox_user"] == 4242
    box = started[0][-1]
    assert box["acct"] == {"signout": True, "account": True,
                           "roblox_user": 4242, "owner": "son"}
    box.update(signed_out=True, signin="needs son's Roblox sign-in: account: nobody",
               step="account", done=1)
    out = CSP.tick(c, P, start=lambda fn, args: started.append(args))
    st = CSP.reseeds(c.store, "crash")["slot-2"]
    assert st["state"] == "needs_signin" and st["signout"] is False
    assert st["signed_out"] == "abc123" and out[0]["kind"] == "slot_needs_signin"
    hb = CSP.status(c.store, ["crash"])["crash"]["slot-2"]
    assert hb["signin_id"] == "abc123" and hb["signed_out"] == "abc123"
    CSP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 1                                         # not before RETRY_SIGNIN_S
    monkeypatch.setattr(CSP, "RETRY_SIGNIN_S", 0)
    CSP.tick(c, P, start=lambda fn, args: started.append(args))
    assert len(started) == 2 and "signout" not in started[1][-1]["acct"]   # never twice
    started[1][-1].update(ok=True, doctor=["ok account: 4242"], done=1)
    CSP.tick(c, P, start=lambda fn, args: started.append(args))
    assert CSP.blocked(c.store, "crash", "slot-2", P.profile) == ""
    # a new sign-in in the settings starts over, signed out again
    P.profile.raw["slots"]["slot-2"]["signin_id"] = "def456"
    assert CSP.blocked(c.store, "crash", "slot-2", P.profile)
    CSP.tick(c, P, start=lambda fn, args: started.append(args))
    assert CSP.reseeds(c.store, "crash")["slot-2"]["signout"] is True


def test_the_order_starts_the_signin_and_a_stale_settings_copy_never_restarts_one():
    # the settings still carry an older sign-in (applied late); the order's newer one wins
    c, P = _c({**REMOTE, **SIGNIN_CFG})
    CSP.tick(c, P, start=lambda fn, args: None)                      # abc123 begun
    CSP.assigned(c, P, "slot-2", "victor", reseed=True,
                 signin={"signin_id": "new999", "owner": "son", "roblox_user": 4242})
    st = CSP.reseeds(c.store, "crash")["slot-2"]
    assert st["signin_id"] == "new999" and st["signout"] is True and "abc123" in st["seen"]
    CSP.tick(c, P, start=lambda fn, args: None)
    assert CSP.reseeds(c.store, "crash")["slot-2"]["signin_id"] == "new999"
    assert "needs son's Roblox sign-in" in CSP.blocked(c.store, "crash", "slot-2", P.profile)
    # stale settings with no sign-in at all (a move back): the order still blocks the slot
    c2, P2 = _c(dict(REMOTE))
    CSP.assigned(c2, P2, "slot-2", "victor", reseed=True,
                 signin={"signin_id": "s2", "owner": "son", "roblox_user": 1})
    assert CSP.blocked(c2.store, "crash", "slot-2", P2.profile)
    # Check again with the same sign-in keeps it and takes the owner's id as it is now
    CSP.assigned(c2, P2, "slot-2", "victor", retry=True,
                 signin={"signin_id": "s2", "owner": "son", "roblox_user": 777})
    st = CSP.reseeds(c2.store, "crash")["slot-2"]
    assert st["signin_id"] == "s2" and st["roblox_user"] == 777 and st["signout"] is True


def test_an_older_order_delivered_again_never_restarts_its_signin():
    c, P = _c(dict(REMOTE))
    CSP.assigned(c, P, "slot-2", "victor", reseed=True,
                 signin={"signin_id": "s1", "owner": "son", "roblox_user": 1})
    CSP.assigned(c, P, "slot-2", "victor", reseed=True,
                 signin={"signin_id": "s2", "owner": "kid", "roblox_user": 2})
    out = CSP.assigned(c, P, "slot-2", "victor", reseed=True,
                       signin={"signin_id": "s1", "owner": "son", "roblox_user": 1})
    assert "ignored" in out["detail"]
    st = CSP.reseeds(c.store, "crash")["slot-2"]
    assert st["signin_id"] == "s2" and st["owner"] == "kid"


def test_a_move_inside_one_user_stores_nothing_new_and_a_reseed_keeps_a_signin():
    c, P = _c(dict(REMOTE))
    CSP.assigned(c, P, "slot-2", "victor", reseed=True)
    assert not set(CSP.ACCOUNT_KEYS) & set(CSP.reseeds(c.store, "crash")["slot-2"])
    assert CSP.status(c.store, ["crash"])["crash"]["slot-2"].keys() == {
        "state", "detail", "ts", "step", "doctor"}
    c2, P2 = _c({**REMOTE, **SIGNIN_CFG})
    CSP.tick(c2, P2, start=lambda fn, args: None)
    CSP.assigned(c2, P2, "slot-2", "victor", reseed=True)          # the order came after
    st = CSP.reseeds(c2.store, "crash")["slot-2"]
    assert st["signin_id"] == "abc123" and st["signout"] is True
    with pytest.raises(CSP.SlotPoolError, match="Use anyway cannot skip"):
        CSP.assigned(c2, P2, "slot-2", "victor", accept=True)


def test_a_windows_slot_that_changed_users_is_never_manual():
    c, P = _c({"container": "", "host": "victor@pc", "os": "windows", **SIGNIN_CFG})
    started = []
    CSP.tick(c, P, start=lambda fn, args: started.append(args))
    st = CSP.reseeds(c.store, "crash")["slot-2"]
    # v0.181.348 (D61): one with Studio gates and a lanes account is reset by Foundry
    # (tests/coordinator/test_windows_studio_reset_d61_v348.py); this one has neither
    assert not started and st["state"] == "needs_signin"
    assert "-StudioUser and -LanesUser" in st["detail"]
    assert CSP.blocked(c.store, "crash", "slot-2", P.profile)


def test_the_worker_signs_out_then_checks_the_account_first(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: signed out: removed the Studio sign-in volume x\n"
                                    "reseed: ok project=crash game=crash")),
        ("--account-only", (1, "ok container: up\nFAIL account: nobody is signed in to Roblox")),
    ], seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda *a: pytest.fail("no push before the account"))
    box = {"acct": {"signout": True, "account": True, "roblox_user": 4242, "owner": "son"}}
    CSP._reseed_work({**REMOTE, "id": "slot-2"}, "crash", "C:/w", "main", box)
    texts = [" ".join(a) for a in seen]
    assert any("reseed --slot slot-2 --project crash --game crash --signout" in t for t in texts)
    assert any("doctor --slot slot-2 --account-only --roblox-user 4242" in t for t in texts)
    assert box["signed_out"] and "needs son's Roblox sign-in" in box["signin"]


def test_another_account_on_the_slot_is_signed_out_again(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("--signout", (0, "reseed: signed out: removed it\nreseed: ok")),
        ("foundry-slot reseed", (0, "reseed: ok")),
        ("--account-only", (1, "ok container: up\nFAIL account: Studio is signed in as Roblox "
                               "user 99, not 4242 (needs sign-in on the slot desktop)")),
    ], seen))
    box = {"acct": {"account": True, "roblox_user": 4242, "owner": "son"}}
    CSP._reseed_work({**REMOTE, "id": "slot-2"}, "crash", "C:/w", "main", box)
    assert sum("--signout" in " ".join(a) for a in seen) == 1
    assert box["signed_out"] and "signed out again" in box["signin"]


def test_an_older_host_that_did_not_sign_out_stops_the_reseed(monkeypatch):
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok project=crash game=crash"))], []))
    box = {"acct": {"signout": True, "account": True, "roblox_user": 4242}}
    CSP._reseed_work({**REMOTE, "id": "slot-2"}, "crash", "C:/w", "main", box)
    assert "did not sign the slot out" in box["error"] and not box.get("signed_out")


def test_the_full_doctor_checks_the_account_and_passes(monkeypatch):
    seen = []
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: ok")),
        ("--account-only", (0, "ok container: up\nok account: Studio is signed in as 4242")),
        ("slot-checkout", (0, "SLOT-CHECKOUT abc OK")),
        ("foundry-slot doctor", (0, "ok container: up\nok account: Studio is signed in as 4242")),
    ], seen))
    monkeypatch.setattr(SK, "keep_fresh", lambda *a: {"ok": True, "detail": ""})
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    box = {"acct": {"account": True, "roblox_user": 4242, "owner": "son"}}
    CSP._reseed_work({**REMOTE, "id": "slot-2"}, "crash", "C:/w", "main", box)
    assert box.get("ok"), box
    texts = [" ".join(a) for a in seen]
    assert not any("--signout" in t for t in texts)
    assert any("--project crash --place-id 333 --roblox-user 4242" in t for t in texts)


def test_no_roblox_id_needs_the_owner_to_set_it(monkeypatch):
    monkeypatch.setattr(SK, "_run", _runner([
        ("foundry-slot reseed", (0, "reseed: signed out: removed it\nreseed: ok"))], []))
    box = {"acct": {"signout": True, "account": True, "owner": "son"}}
    CSP._reseed_work({**REMOTE, "id": "slot-2"}, "crash", "C:/w", "main", box)
    assert box["signed_out"] and "son has no Roblox user id" in box["signin"]


# ------------------------------------------------------------------------ the slot host script

def test_the_host_script_signs_out_and_checks_the_account():
    s = SCRIPT.read_text(encoding="utf-8")
    assert '--signout) SIGNOUT=1' in s and '--roblox-user) ROBLOX_ARG=' in s
    assert '{{if eq .Destination "/home/studio"}}{{.Name}}' in s and 'docker volume rm "$vol"' in s
    assert "is still there: not signed out" in s and "reseed: signed out" in s
    assert "COMPOSE_FILE names the lanes file" in s and "grep -q '^/srv/foundry-lanes'" in s
    assert "label=com.docker.compose.volume=studio-home" in s and 'vol="${p}_studio-home"' not in s
    assert "StudioService" in s and "GetUserId" in s and 'DOCTOR-$nonce place=' in s
    assert '"$ROBLOX_ARG") ok "account: Studio is signed in as Roblox user $uid"' in s
    r = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    r = subprocess.run(["bash", str(SCRIPT), "doctor", "--account-only"], capture_output=True,
                       text=True)
    assert r.returncode == 2 and "--account-only needs --roblox-user" in r.stderr
    r = subprocess.run(["bash", str(SCRIPT), "doctor", "--roblox-user", "12a"],
                       capture_output=True, text=True)
    assert r.returncode == 2 and "takes a Roblox user id" in r.stderr
