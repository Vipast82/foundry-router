"""v0.181.323: non-admin enrollment (Roblox game factory plan phase 4, item 4.8, plan 9.2 item 5
and 9.3, D28). A user makes an enrollment code for their own project on My account, the
workstation and the keys its enrollment makes are theirs and limited to their projects, the
keys keep the orchestration and telemetry scopes (the routes keep to the user's projects since
v0.181.322), and a machine that already runs another user's client refuses the code."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foundry_router import client_auth
from tests.test_isolation_v317 import COORD, H, PW, SON_KEY, env  # noqa: F401


def _son(env):                                                  # noqa: F811
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/auth/login", json={"username": "son", "password": PW}).status_code == 200
    csrf = c.get("/control/api/session").json()["csrf"]
    return c, {"x-foundry-csrf": csrf}


@pytest.fixture()
def menv(env):                                                  # noqa: F811
    app = env["app"]
    app.state.tls = {"fingerprint": "", "port": 11443}      # a listener (the fixture's True)
    if not any(getattr(r, "path", "") == "/auth/me/machines" for r in app.routes):
        from foundry_router.my_machines import router
        app.include_router(router)
    return env


def test_a_user_adds_a_workstation_for_their_own_project(menv):
    svc = menv["svc"]
    c, h = _son(menv)
    r = c.get("/auth/me/machines")
    assert r.status_code == 200 and r.json()["projects"] == ["sonsgame"]
    assert c.post("/auth/me/machines", json={"name": "son-pc", "project": "sonsgame"}).status_code == 403
    r = c.post("/auth/me/machines", headers=h, json={"name": "son-pc", "project": "animaluprising"})
    assert r.status_code == 403                                      # not his project
    r = c.post("/auth/me/machines", headers=h, json={"name": "son-pc", "project": "sonsgame"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["code"] and out["install"]
    from foundry_router.owners import machine_owner
    assert machine_owner(svc, svc.machines.get("son-pc")) == "son"
    assert [m["name"] for m in c.get("/auth/me/machines").json()["machines"]] == ["son-pc"]
    # a fresh code, and revoking it, only for his own
    assert c.post("/auth/me/machines/son-pc/code", headers=h).status_code == 200
    svc.machines.add("victors-ws", "workstation", "animaluprising", "", "", "", "ops")
    assert c.post("/auth/me/machines/victors-ws/code", headers=h).status_code == 404
    assert c.post("/auth/me/machines/victors-ws/revoke", headers=h).status_code == 404
    r = c.post("/auth/me/machines", headers=h, json={"name": "victors-ws", "project": "sonsgame"})
    assert r.status_code == 200 and r.json()["machine"]["name"] == "son-victors-ws"  # his prefix
    svc.machines.add("son-taken", "workstation", "animaluprising", "", "", "", "ops")
    r = c.post("/auth/me/machines", headers=h, json={"name": "son-taken", "project": "sonsgame"})
    assert r.status_code == 409                                       # someone else's machine
    assert c.post("/auth/me/machines/son-pc/revoke", headers=h).status_code == 200


def test_an_admin_key_session_has_no_machines_here(menv):
    c = TestClient(menv["peer"], base_url="https://testserver")
    assert c.get("/auth/me/machines").status_code == 401
    assert c.get("/auth/me/machines", headers=H).status_code in (401, 403)


def test_the_installer_refuses_another_users_code(tmp_path, monkeypatch):
    from foundry_client import workstation as W
    # a machine enrolled for victor: said here, not read from this PC's own secret store (where
    # a developer's enrolment key made it pass, and an empty store on Linux made it fail)
    monkeypatch.setattr(W, "enrolled_before", lambda p: True)
    cfg = tmp_path / "client.toml"
    cfg.write_text("[client]\n", encoding="utf-8")
    (tmp_path / W.OWNER_FILE).write_text("victor\n", encoding="utf-8")
    son = {"owner": "son", "owner_admin": False}
    with pytest.raises(W.OtherUser) as e:
        W.apply({"kind": "workstation", "project": "sonsgame", **son,
                 "keys": {"X": "y"}}, root=str(tmp_path / "root"), cfg_path=cfg)
    assert "one user per machine" in str(e.value)
    # the same user, an older router (no owner), an admin's code or repair, a fresh machine:
    # no refusal
    assert W.check_owner({"owner": "victor", "owner_admin": True}, cfg, False) == "victor"
    assert W.check_owner({}, cfg, False) == "victor"
    assert W.check_owner({"owner": "daughter", "owner_admin": True}, cfg, False) == "daughter"
    assert W.check_owner(son, cfg, True) == "son"
    # a client set up before owners were recorded is an admin's: a user's code is refused
    (tmp_path / W.OWNER_FILE).unlink()
    with pytest.raises(W.OtherUser):
        W.check_owner(son, cfg, False)
    assert W.enroll_fields(cfg) == {"machine_owner": "", "has_client": True}


def test_the_setup_wizard_says_one_user_per_machine():
    src = (Path(__file__).resolve().parents[1] / "foundry_client" / "setup_api.py").read_text(
        encoding="utf-8")
    assert "except workstation.OtherUser as e:" in src and "SetupError(409" in src


def test_enrolling_a_users_workstation_makes_keys_of_that_user(menv, monkeypatch):
    """The enrollment answer names the owner (D28), the keys belong to the son, keep the
    orchestration and telemetry scopes and act only on his projects; an admin's workstation
    still makes keys with no owner."""
    svc = menv["svc"]
    c, h = _son(menv)
    r = c.post("/auth/me/machines", headers=h, json={"name": "son-pc", "project": "sonsgame"})
    code = r.json()["code"]
    e = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "SONPC"})
    assert e.status_code == 200, e.text
    ans = e.json()
    assert ans["owner"] == "son" and ans["project"] == "sonsgame"
    keys = {x.name: x for x in svc.config_store.config.clients if x.name.startswith("son-pc")}
    assert keys and all(getattr(k, "owner", "") == "son" for k in keys.values())
    ck = ans["keys"]["FOUNDRY_COORDINATOR_KEY"]
    H2 = {"Authorization": "Bearer " + ck}
    from foundry_router.control_center import CONTRACT
    hb = {"contract": CONTRACT, "source": {"id": "coordinator:son-pc", "kind": "coordinator"},
          "projects": ["sonsgame"]}
    assert c.post("/v1/foundry/telemetry/heartbeat", headers=H2, json=hb).status_code == 200
    r = c.post("/v1/foundry/work/sessions", headers=H2, json={
        "session_id": "son_pc_1", "project_id": "animaluprising"})
    assert r.status_code == 403
    r = c.post("/v1/foundry/work/sessions", headers=H2, json={
        "session_id": "son_pc_1", "project_id": "sonsgame"})
    assert r.status_code == 200, r.text
    # an admin's workstation: keys with no owner, as before
    from foundry_router import machines as M
    svc.machines.add("victors-ws", "workstation", "animaluprising", "", "", "", "ops")
    code2, _ = svc.machines.mint("victors-ws", 30)
    e2 = c.post("/v1/foundry/enroll", json={"code": code2, "hostname": "STRATA"})
    assert e2.status_code == 200, e2.text
    vk = [x for x in svc.config_store.config.clients if x.name.startswith("victors-ws")]
    assert vk and all(not getattr(k, "owner", "") for k in vk)
    assert e2.json()["owner"] in ("victor", "")
    assert e2.json()["owner_admin"] is True and ans["owner_admin"] is False
    # an owner read that fails refuses the enrollment before the code is spent
    from foundry_router.owners import _set_owner
    svc.machines.add("son-pc2", "workstation", "sonsgame", "", "", "", "")
    _set_owner(svc, "machine", "son-pc2", "son")
    code3, _ = svc.machines.mint("son-pc2", 30)

    def boom(*a, **k):
        raise RuntimeError("db gone")
    with monkeypatch.context() as mp:
        mp.setattr("foundry_router.owners.live_owner", boom)
        e3 = c.post("/v1/foundry/enroll", json={"code": code3, "hostname": "X"})
    assert e3.status_code == 503
    assert not [x for x in svc.config_store.config.clients if x.name.startswith("son-pc2")]
    assert svc.machines.peek(code3)                                  # not spent


def test_d28_the_router_refuses_another_users_code_before_it_is_spent(menv):
    svc = menv["svc"]
    c, h = _son(menv)
    code = c.post("/auth/me/machines", headers=h, json={"name": "son-pc", "project": "sonsgame"}
                  ).json()["code"]
    for body in ({"machine_owner": "victor"}, {"has_client": True}):
        r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "STRATA", **body})
        assert r.status_code == 409 and "one user per PC" in r.text, r.text
    assert svc.machines.peek(code)                                   # still usable elsewhere
    r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "SONPC",
                                           "machine_owner": "son", "has_client": True})
    assert r.status_code == 200, r.text


def test_a_workstation_following_a_users_project_stays_the_admins(menv):
    """An admin's workstation with a Studio slot for the son's project is not on his My machines,
    and enrolling it makes keys with no owner and hands out the slot's code, as before; a
    workstation of his own never hands out a slot code."""
    svc = menv["svc"]
    c, h = _son(menv)
    svc.machines.add("ws-son", "workstation", "sonsgame", "ws-son-studio", "", "", "ops")
    svc.machines.add("ws-son-studio", "slot", "sonsgame", "", "", "", "ops")
    assert "ws-son" not in [m["name"] for m in c.get("/auth/me/machines").json()["machines"]]
    assert c.post("/auth/me/machines/ws-son/code", headers=h).status_code == 404
    code, _ = svc.machines.mint("ws-son", 30)
    e = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "X"})
    assert e.status_code == 200 and e.json()["studio"] and e.json()["owner_admin"] is True
    # his own machine with a slot name set by hand: no slot code
    from foundry_router.owners import _set_owner
    svc.machines.add("son-box", "workstation", "sonsgame", "ws-son-studio", "", "", "ops")
    _set_owner(svc, "machine", "son-box", "son")
    code, _ = svc.machines.mint("son-box", 30)
    e = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "Y"})
    assert e.status_code == 200 and e.json()["studio"] is None


def test_a_project_moved_away_makes_no_keys_and_revoke_then_remove(menv):
    svc = menv["svc"]
    c, h = _son(menv)
    code = c.post("/auth/me/machines", headers=h, json={"name": "son-pc", "project": "sonsgame"}
                  ).json()["code"]
    from foundry_router.owners import _set_owner, clear_cache
    _set_owner(svc, "project", "sonsgame", "victor")
    clear_cache()
    r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "SONPC"})
    assert r.status_code == 403 and "no longer" in r.text
    assert not [x for x in svc.config_store.config.clients if x.name.startswith("son-pc")]
    assert c.post("/auth/me/machines/son-pc/code", headers=h).status_code == 403
    _set_owner(svc, "project", "sonsgame", "son")
    clear_cache()
    code = c.post("/auth/me/machines/son-pc/code", headers=h).json()["code"]
    assert c.post("/v1/foundry/enroll", json={"code": code, "hostname": "SONPC"}).status_code == 200
    assert c.post("/auth/me/machines/son-pc/remove", headers=h).status_code == 409
    assert c.post("/auth/me/machines/son-pc/revoke", headers=h).status_code == 200
    assert all(not k.enabled for k in svc.config_store.config.clients if k.name.startswith("son-pc"))
    assert c.post("/auth/me/machines/son-pc/remove", headers=h).status_code == 200
    assert not svc.machines.get("son-pc")
    assert not [x for x in svc.config_store.config.clients if x.name.startswith("son-pc")]
    assert client_auth.USERS_KEY_DROPS == ("admin", "owner")


def test_a_code_dies_when_the_machine_changes_hands_or_is_revoked(menv):
    """An owner change cancels the pending code; a user's code redeemed after its machine went
    to someone else makes no keys; a revoke that lands after the redeem wins; a turned-off
    user's code makes no keys; a new code is refused while an admin's keys hold the names."""
    svc = menv["svc"]
    c, h = _son(menv)
    from foundry_router.owners import _set_owner, clear_cache
    code = c.post("/auth/me/machines", headers=h, json={"name": "son-pc", "project": "sonsgame"}
                  ).json()["code"]
    assert svc.machines.get("son-pc")["code_owner"] == "son"
    _set_owner(svc, "machine", "son-pc", "")                        # handed back to the admin
    clear_cache()
    assert not svc.machines.peek(code)
    # the same, but the owner changes after the code was peeked: the redeem refuses
    _set_owner(svc, "machine", "son-pc", "son")
    clear_cache()
    code = c.post("/auth/me/machines/son-pc/code", headers=h).json()["code"]
    svc.db.execute("UPDATE machines SET owner='' WHERE name='son-pc'")   # behind the route's back
    clear_cache()
    r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "SONPC"})
    assert r.status_code == 403 and "owner changed" in r.text
    assert not [x for x in svc.config_store.config.clients if x.name.startswith("son-pc")]
    # a revoke that lands after the redeem
    svc.db.execute("UPDATE machines SET owner='son' WHERE name='son-pc'")
    clear_cache()
    code = c.post("/auth/me/machines/son-pc/code", headers=h).json()["code"]
    svc.db.execute("UPDATE machines SET revoked_ts=1 WHERE name='son-pc'")
    r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "SONPC"})
    assert r.status_code == 409 and "revoked" in r.text
    assert not [x for x in svc.config_store.config.clients if x.name.startswith("son-pc")]
    # an admin's keys under the names: no new code
    svc.config_store.save(lambda raw: raw["clients"].append(
        {"name": "son-pc-kilo", "key_hash": "x" * 64, "key_hint": "x", "scopes": ["inference"]}))
    assert c.post("/auth/me/machines/son-pc/code", headers=h).status_code == 409
    svc.config_store.save(lambda raw: raw.__setitem__("clients", [
        x for x in raw["clients"] if x["name"] != "son-pc-kilo"]))
    # a turned-off user's code
    code = c.post("/auth/me/machines/son-pc/code", headers=h).json()["code"]
    svc.db.execute("UPDATE users SET enabled=0 WHERE name='son'")
    clear_cache()
    r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "SONPC"})
    assert r.status_code == 403
    assert not [x for x in svc.config_store.config.clients if x.name.startswith("son-pc")]


def test_the_wizard_and_installer_treat_an_unenrolled_client_toml_as_fresh(tmp_path, monkeypatch):
    """The client writes client.toml on its first run, before the setup wizard: that machine
    is fresh for D28 (a user's first install is never refused)."""
    from foundry_client import workstation as W
    # enrolled() reads the user's secret store; here: no coordinator key stored
    monkeypatch.setattr(W, "enrolled", lambda p=None: {"enrolled": False})
    cfg = tmp_path / "client.toml"
    cfg.write_text('[client]\n[workspace]\nproject = ""\n', encoding="utf-8")
    assert W.enroll_fields(cfg) == {"machine_owner": "", "has_client": False}
    assert W.check_owner({"owner": "son", "owner_admin": False}, cfg,
                         not W.enrolled_before(cfg)) == "son"
    # the installers' own reading of the same file
    for f in ("install/workstation.ps1", "install/workstation.sh"):
        src = (Path(__file__).resolve().parents[1] / f).read_text(encoding="utf-8")
        i = src.index("def _owner_fields():")
        j = src.index("\ncmd = sys.argv[1]", i)
        ns: dict = {}
        exec("import os\n" + src[i:j], ns)                          # noqa: S102
        import os
        os.environ["FOUNDRY_CLIENT_CONFIG"] = str(cfg)
        try:
            assert ns["_owner_fields"]() == {"machine_owner": "", "has_client": False}, f
            cfg.write_text('[workspace]\nproject = "sonsgame"\n', encoding="utf-8")
            (tmp_path / W.OWNER_FILE).write_text("son\n", encoding="utf-8")
            assert ns["_owner_fields"]() == {"machine_owner": "son", "has_client": True}, f
            cfg.write_text('[client]\n[workspace]\nproject = ""\n', encoding="utf-8")
            (tmp_path / W.OWNER_FILE).unlink()
        finally:
            del os.environ["FOUNDRY_CLIENT_CONFIG"]
