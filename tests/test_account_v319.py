"""v0.181.319: My account (Roblox game factory plan phase 4, item 4.5 second part, plan 10.3):
a signed-in user's own password, Roblox user id, sessions and keys, and the role menus."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_router import users as U
from tests.as_owner import signed_in_admin  # noqa: F401  (every owner change here is a signed-in admin's)

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "foundry_router" / "ui" / "static"
PW = "correct horse battery"
KEY = "fnd_admin_key_123456"
H = {"Authorization": "Bearer " + KEY}


class Peer:
    def __init__(self, app, addr="192.168.0.20"):
        self.app, self.addr = app, addr

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "client": (self.addr, 50123)}
        await self.app(scope, receive, send)


@pytest.fixture()
def env(app, monkeypatch):
    from foundry_router import machines
    from foundry_router.client_keys import hash_key
    monkeypatch.setattr(machines, "_project_ids", lambda svc: ["animaluprising", "sonsgame"])
    svc = app.state.services
    svc.config_store.save(lambda raw: raw.update(
        clients=[{"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]}]))
    peer = Peer(app)
    with TestClient(peer, base_url="https://testserver") as c:
        for name, role in (("victor", "admin"), ("son", "user")):
            assert c.post("/admin/api/users", json={"name": name, "role": role,
                                                    "password": PW}).status_code == 200
        app.state.tls = True
        assert c.post("/admin/api/config/users_auth", json={"enabled": True},
                      headers=H).status_code == 200
        assert c.post("/admin/api/owners", headers=H, json={
            "kind": "project", "name": "sonsgame", "owner": "son"}).status_code == 200
        yield {"c": c, "peer": peer, "svc": svc, "app": app}


def _login(env, name="son", pw=PW):
    c = TestClient(env["peer"], base_url="https://testserver")
    r = c.post("/auth/login", json={"username": name, "password": pw})
    assert r.status_code == 200, r.text
    return c, {"x-foundry-csrf": c.cookies.get(U.HOST_PREFIX + U.CSRF_COOKIE)}


def _users_off(env):
    """As the owner does it: nobody else can (v0.181.403)."""
    from unittest import mock
    with mock.patch("foundry_router.usage_stop.the_owner", lambda: "victor"):
        env["svc"].config_store.save(lambda raw: raw["users_auth"].update(enabled=False))


def test_my_account_shows_me(env):
    c, _ = _login(env)
    me = c.get("/auth/me").json()
    assert me["user"] == "son" and me["role"] == "user"
    assert me["projects"] == ["sonsgame"] and me["keys"] == []
    assert [s["current"] for s in me["sessions"]] == [True]
    assert set(me["key_scopes"]) == {"inference", "media", "operator", "secrets"}
    a, _ = _login(env, "victor")
    assert a.get("/auth/me").json()["projects"] is None          # an admin sees every project
    r = c.get("/ui/account")
    assert r.status_code == 200 and "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_who_may_use_it(env):
    anon = TestClient(env["peer"], base_url="https://testserver")
    assert anon.get("/auth/me").status_code == 401
    k = TestClient(env["peer"], base_url="https://testserver")
    assert k.post("/auth/login", json={"key": KEY}).status_code == 200
    assert k.get("/auth/me").json()["error"]["code"] == "no_account"
    c, h = _login(env)
    assert c.post("/auth/me", json={"roblox_user_id": 5}).status_code == 403       # no CSRF header
    assert c.post("/auth/me", json={"roblox_user_id": 5},
                  headers={**h, "origin": "https://evil.example"}).status_code == 403
    _users_off(env)
    assert c.get("/auth/me").status_code == 409


def test_roblox_user_id(env):
    c, h = _login(env)
    r = c.post("/auth/me", json={"roblox_user_id": 12345}, headers=h)
    assert r.status_code == 200 and r.json()["roblox_user_id"] == 12345
    assert c.post("/auth/me", json={"roblox_user_id": -3}, headers=h).status_code == 400
    assert c.post("/auth/me", json={"role": "admin"}, headers=h).status_code == 400
    assert U.store(env["app"]).get("son")["role"] == "user"
    assert c.post("/auth/me", json={"roblox_user_id": None}, headers=h).json()["roblox_user_id"] is None


def test_password_change(env):
    other, _ = _login(env)
    c, h = _login(env)
    r = c.post("/auth/me/password", json={"current": "wrong password!", "new": "a new long password"}, headers=h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "bad_password"
    r = c.post("/auth/me/password", json={"current": PW, "new": "short"}, headers=h)
    assert r.status_code == 400
    r = c.post("/auth/me/password", json={"current": PW, "new": "a new long password"}, headers=h)
    assert r.status_code == 200, r.text
    assert other.get("/auth/me").status_code == 401             # every other session ended
    assert c.get("/auth/me").status_code == 200                 # this browser got a new one
    _login(env, "son", "a new long password")
    bad = TestClient(env["peer"], base_url="https://testserver")
    assert bad.post("/auth/login", json={"username": "son", "password": PW}).status_code == 401


def test_sessions_are_my_own(env):
    other, _ = _login(env)
    vic, _ = _login(env, "victor")
    c, h = _login(env)
    me = c.get("/auth/me").json()
    mine = [s["id"] for s in me["sessions"] if not s["current"]]
    assert len(mine) == 1
    vid = [s["id"] for s in vic.get("/auth/me").json()["sessions"]][0]
    assert c.post(f"/auth/me/sessions/{vid}/end", headers=h).status_code == 404
    assert vic.get("/auth/me").status_code == 200
    assert c.post(f"/auth/me/sessions/{mine[0]}/end", headers=h).status_code == 200
    assert other.get("/auth/me").status_code == 401


def test_my_keys(env):
    c, h = _login(env)
    for scopes in (["admin"], ["telemetry"], ["orchestration"], ["inference", "admin"]):
        r = c.post("/auth/me/keys", json={"name": "k-" + scopes[-1], "scopes": scopes}, headers=h)
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_scope", scopes
    for bad in ("foundry:operator-chat", "user:victor", "x:y"):
        r = c.post("/auth/me/keys", json={"name": bad, "scopes": ["inference"]}, headers=h)
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_name", bad
    r = c.post("/auth/me/keys", json={"name": "sons-kilo", "scopes": ["inference", "operator"]}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["client"]["name"] == "son.sons-kilo"              # always under the user's name
    assert c.post("/auth/me/keys", json={"name": "son.sons-kilo"}, headers=h).status_code == 409
    key = r.json()["key"]
    cl = next(x for x in env["svc"].config_store.config.clients if x.name == "son.sons-kilo")
    assert cl.owner == "son" and sorted(cl.scopes) == ["inference", "operator"]
    # the key works, limited to the owner's projects
    k = TestClient(env["peer"], base_url="https://testserver")
    r = k.post("/control/api/login", json={"key": key})
    assert r.status_code == 200
    assert k.get("/control/api/session").json()["projects"] == ["sonsgame"]
    # never another user's key
    assert c.post("/auth/me/keys/ops/delete", headers=h).status_code == 404
    assert c.post("/auth/me/keys/ops/rotate", headers=h).status_code == 404
    assert any(x.name == "ops" for x in env["svc"].config_store.config.clients)
    r = c.post("/auth/me/keys/son.sons-kilo/rotate", headers=h)
    assert r.status_code == 200 and r.json()["key"] != key
    assert k.get("/control/api/session").status_code == 401      # the old key's session ended
    assert c.post("/auth/me/keys/son.sons-kilo/delete", headers=h).status_code == 200
    assert not any(x.name == "son.sons-kilo" for x in env["svc"].config_store.config.clients)
    for i in range(10):
        assert c.post("/auth/me/keys", json={"name": f"k{i}"}, headers=h).status_code == 200
    r = c.post("/auth/me/keys", json={"name": "k10"}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "too_many"


def test_role_menus():
    idx = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'if (s.role === "user") { location.replace("/ui/account"); return; }' in idx
    for page in ("control.html", "automation.html"):
        s = (STATIC / page).read_text(encoding="utf-8")
        assert 'id="btn-account"' in s and 'href="/ui/account"' in s
    assert 'if (s.role === "user") { const d = document.getElementById("btn-dashboard")' in \
        (STATIC / "automation.html").read_text(encoding="utf-8")


def test_an_admin_rotating_or_deleting_a_key_ends_its_control_sessions(env):
    from foundry_router.client_keys import hash_key
    env["svc"].config_store.save(lambda raw: raw["clients"].append(
        {"name": "op2", "key_hash": hash_key("fnd_op2_key_123456"), "scopes": ["operator"]}))
    k = TestClient(env["peer"], base_url="https://testserver")
    assert k.post("/control/api/login", json={"key": "fnd_op2_key_123456"}).status_code == 200
    assert k.get("/control/api/session").status_code == 200
    a = env["c"]
    assert a.post("/admin/api/setup/clients/op2/rotate", headers=H).status_code == 200
    assert k.get("/control/api/session").status_code == 401
    r = a.post("/admin/api/setup/clients/op2/rotate", headers=H)
    k2 = TestClient(env["peer"], base_url="https://testserver")
    assert k2.post("/control/api/login", json={"key": r.json()["key"]}).status_code == 200
    assert a.delete("/admin/api/setup/clients/op2", headers=H).status_code == 200
    assert k2.get("/control/api/session").status_code == 401


def _key(env, c, h, scopes=("inference", "operator")):
    r = c.post("/auth/me/keys", json={"name": "tool", "scopes": list(scopes)}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["key"]


def test_a_users_keys_stop_when_users_are_off_or_the_user_is_disabled(env):
    c, h = _login(env)
    key = _key(env, c, h)
    kh = {"Authorization": "Bearer " + key}
    k = TestClient(env["peer"], base_url="https://testserver")
    assert k.post("/control/api/login", json={"key": key}).status_code == 200
    assert k.get("/v1/models", headers=kh).status_code == 200
    # users turned off: nothing would hold the key to its user's projects
    _users_off(env)
    r = k.get("/v1/models", headers=kh)
    assert r.status_code == 403 and "key_owner_off" in r.text
    assert k.get("/control/api/session").status_code == 401
    k2 = TestClient(env["peer"], base_url="https://testserver")
    assert k2.post("/control/api/login", json={"key": key}).status_code == 401
    # users on again, the user disabled: still refused
    env["svc"].config_store.save(lambda raw: raw["users_auth"].update(enabled=True))
    assert k.get("/v1/models", headers=kh).status_code == 200
    U.store(env["app"]).save({"name": "son", "enabled": False}, True)
    assert k.get("/v1/models", headers=kh).status_code == 403


def test_a_session_ends_when_its_key_name_gets_a_new_key(env):
    """A machine's enrollment (or a lane key) can replace a key under the same name: the
    control-center session made with the old key ends (it is fingerprinted)."""
    from foundry_router.client_keys import hash_key
    c, h = _login(env)
    key = _key(env, c, h)
    k = TestClient(env["peer"], base_url="https://testserver")
    assert k.post("/control/api/login", json={"key": key}).status_code == 200

    def replace(raw):
        for x in raw["clients"]:
            if x["name"] == "son.tool":
                x.update(key_hash=hash_key("fnd_new_relay_key_1"), owner="")
    env["svc"].config_store.save(replace)
    assert k.get("/control/api/session").status_code == 401


def test_a_password_change_never_undoes_an_admins_change(env):
    """A user's own writes touch only their own column and only while they are still enabled
    with the role their session has (an admin's demotion or disabling wins)."""
    c, h = _login(env)
    users = U.store(env["app"])
    users.save({"name": "son", "enabled": False}, True)
    with pytest.raises(U.UserError):
        users.set_own_password("son", "user", "another long password")
    with pytest.raises(U.UserError):
        users.set_own_rid("son", 5)
    with pytest.raises(U.UserError):
        users.new_session_if("son", "user", "1.2.3.4", 1, "password")
    assert users.get("son")["enabled"] is False or not users.get("son")["enabled"]
    users.save({"name": "son", "enabled": True}, True)
    # a save that leaves fields out keeps what is stored at the moment of the write
    users.save({"name": "son", "role": "admin"}, True)
    users.save({"name": "son", "roblox_user_id": 9}, True)
    assert users.get("son")["role"] == "admin"


def test_moving_a_key_away_from_a_user_retires_its_value(env):
    c, h = _login(env)
    key = _key(env, c, h)
    kh = {"Authorization": "Bearer " + key}
    assert c.get("/v1/models", headers=kh).status_code == 200
    a = env["c"]
    r = a.post("/admin/api/owners", headers=H, json={"kind": "client", "name": "son.tool", "owner": ""})
    assert r.status_code == 200, r.text
    assert TestClient(env["peer"], base_url="https://testserver").get(
        "/v1/models", headers=kh).status_code == 401              # the son's copy is dead
    # and through the Clients & Keys edit: give it back, rotate, move it away again
    a.patch("/admin/api/setup/clients/son.tool", headers=H, json={"owner": "son"})
    k2 = a.post("/admin/api/setup/clients/son.tool/rotate", headers=H).json()["key"]
    assert c.get("/v1/models", headers={"Authorization": "Bearer " + k2}).status_code == 200
    assert a.patch("/admin/api/setup/clients/son.tool", headers=H,
                   json={"owner": "victor"}).status_code == 200
    assert c.get("/v1/models", headers={"Authorization": "Bearer " + k2}).status_code == 401


def test_key_names_stay_under_the_users_own_name(env):
    c, h = _login(env)
    for bad in ("x.y", "son.x.y", ""):
        r = c.post("/auth/me/keys", json={"name": bad}, headers=h)
        assert r.status_code == 400, bad
    r = c.post("/auth/me/keys", json={"name": "son.ok", "note": "Distributed Foundry lane key"}, headers=h)
    assert r.json()["client"]["name"] == "son.ok"
    assert r.json()["client"]["note"] == "made on My account"


def test_turning_a_key_off_ends_its_control_sessions(env):
    from foundry_router.client_keys import hash_key
    env["svc"].config_store.save(lambda raw: raw["clients"].append(
        {"name": "op3", "key_hash": hash_key("fnd_op3_key_123456"), "scopes": ["operator"]}))
    _users_off(env)
    k = TestClient(env["peer"], base_url="https://testserver")
    assert k.post("/control/api/login", json={"key": "fnd_op3_key_123456"}).status_code == 200
    assert env["c"].patch("/admin/api/setup/clients/op3", headers=H,
                          json={"enabled": False}).status_code == 200
    assert k.get("/control/api/session").status_code == 401
