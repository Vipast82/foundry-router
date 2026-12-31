"""v0.181.371: revoking or deleting a machine ends everything it could still do: its keys, its
code, the control-center sessions its keys opened, its holds on projects, and its ssh key on the
slot hosts. The last three were left on the admin's page."""
import time

import pytest

from tests.test_isolation_v317 import PW, env  # noqa: F401
from tests.test_my_machines_v323 import H, _son, menv  # noqa: F401
from tests.as_owner import signed_in_admin  # noqa: F401  (every owner change here is a signed-in admin's)

PUB = "ssh-ed25519 " + "A" * 68


def _workstation(env, name="lost-pc", by="ops"):                         # noqa: F811
    """An enrolled workstation with a session, a hold on its project and its ssh key given."""
    svc = env["svc"]
    if by == "ops":
        svc.machines.add(name, "workstation", "animaluprising", "", "", "", "ops")
        code, _ = svc.machines.mint(name, 30)
        project = "animaluprising"
    else:
        c, h = _son(env)
        project = "sonsgame"
        code = c.post("/auth/me/machines", headers=h,
                      json={"name": name, "project": project}).json()["code"]
    r = env["c"].post("/v1/foundry/enroll", json={"code": code, "hostname": "PC"})
    assert r.status_code == 200, r.text
    key = name                                        # its coordinator's key
    _give(svc, name, key, project)
    return svc, key


def _give(svc, name, key, project="animaluprising"):
    """What its coordinator holds once it runs: its ssh key, a hold and a session."""
    svc.machines.register_workstation(name.upper(), PUB, key, "192.168.0.40")
    svc.db.execute("INSERT INTO workstation_claims (project, client, name, addr, first_ts, "
                   "last_ts, active) VALUES (?,?,?,?,?,?,1)",
                   (project, key, name, "192.168.0.40", 1, 1))
    svc.control.db.execute("INSERT INTO cc_op_sessions (token_hash, actor, client_id, scopes, "
                           "projects, csrf, created_ts, expires_ts, last_seen, key_fp) VALUES "
                           "(?,?,?,?,?,?,?,?,?,?)", ("h-" + name, name, key, "[]", "[]", "c",
                                                     time.time(), time.time() + 9999, 0, ""))


def _left(svc, name, key):
    """Every credential of the machine that still works."""
    from foundry_router.machines import ws_key_names
    m = svc.machines.get(name) or {}
    return {"keys": [c.name for c in svc.config_store.config.clients
                     if c.name in ws_key_names(name) and c.enabled],
            "code": bool(m.get("code_hash")),
            "sessions": [r["client_id"] for r in svc.db.query(
                "SELECT client_id FROM cc_op_sessions WHERE client_id=?", (key,))],
            "claims": [r["project"] for r in svc.db.query(
                "SELECT project FROM workstation_claims WHERE client=?", (key,))],
            "ssh": [r["name"] for r in svc.db.query(
                "SELECT name FROM workstation_keys WHERE client=?", (key,))]}


NOTHING = {"keys": [], "code": False, "sessions": [], "claims": [], "ssh": []}


@pytest.mark.parametrize("how", ["revoke", "delete", "my-revoke", "my-remove"])
def test_nothing_of_a_lost_machine_works_any_more(menv, how):            # noqa: F811
    mine = how.startswith("my-")
    name = "son-pc" if mine else "lost-pc"
    svc, key = _workstation(menv, name, "son" if mine else "ops")
    svc.machines.mint(name, 30)                       # a code still waiting to be used
    # another machine's things stay
    svc.machines.register_workstation("OTHER", PUB.replace("A", "B"), "other-key", "192.168.0.41")
    before = _left(svc, name, key)
    assert all(before.values()), before
    if mine:
        c, h = _son(menv)
        r = c.post(f"/auth/me/machines/{name}/revoke", headers=h)
        if how == "my-remove":
            # given again after the revoke (a key that was still running): remove takes it too
            svc.machines.register_workstation(name.upper(), PUB, key, "192.168.0.40")
            r = c.post(f"/auth/me/machines/{name}/remove", headers=h)
    elif how == "revoke":
        r = menv["c"].post(f"/admin/api/machines/{name}/revoke", headers=H)
        assert r.json()["ssh_keys_removed"] == 1
    else:
        r = menv["c"].delete(f"/admin/api/machines/{name}", headers=H)
    assert r.status_code == 200, r.text
    assert _left(svc, name, key) == NOTHING
    assert [r["name"] for r in svc.machines.workstations()] == ["OTHER"]


def test_an_enrolment_under_way_loses_to_an_admins_revoke(menv, monkeypatch):  # noqa: F811
    """The code is redeemed, then the machine is revoked, then the keys would be saved."""
    svc, c = menv["svc"], menv["c"]
    for kind in ("workstation", "slot"):
        name = "late-" + kind
        svc.machines.add(name, kind, "animaluprising", "s1" if kind == "slot" else "", "", "", "ops")
        code, _ = svc.machines.mint(name, 30)
        real = svc.config_store.save

        def save(mutate, *a, **k):
            svc.db.execute("UPDATE machines SET revoked_ts=? WHERE name=?", (time.time(), name))
            return real(mutate, *a, **k)
        with monkeypatch.context() as mp:
            mp.setattr(svc.config_store, "save", save)
            r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "PC"})
        assert r.status_code == 409 and "revoked" in r.text, r.text
        assert not [x for x in svc.config_store.config.clients if x.name.startswith(name)]
        # a new code makes it work again
        code, _ = svc.machines.mint(name, 30)
        r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "PC"})
        assert r.status_code == 200, r.text


def test_the_same_ssh_key_under_another_name_goes_too(menv):             # noqa: F811
    svc, _ = _workstation(menv)
    svc.machines.register_workstation("OLD-NAME", PUB, "hand-made", "192.168.0.40")
    svc.machines.register_workstation("OTHER", PUB.replace("A", "B"), "other-key", "192.168.0.41")
    r = menv["c"].post("/admin/api/machines/lost-pc/revoke", headers=H)
    assert r.json()["ssh_keys_removed"] == 2
    assert [r["name"] for r in svc.machines.workstations()] == ["OTHER"]


@pytest.mark.parametrize("how", ["revoke", "delete"])
def test_the_code_its_studio_slot_was_given_ends_with_it(menv, how):     # noqa: F811
    svc, c = menv["svc"], menv["c"]
    svc.machines.add("lost-pc", "workstation", "animaluprising", "lost-pc-studio", "", "", "ops")
    svc.machines.add("lost-pc-studio", "slot", "animaluprising", "s9", "", "", "ops")
    svc.machines.add("else", "slot", "animaluprising", "s8", "", "", "ops")
    code, _ = svc.machines.mint("lost-pc", 30)
    r = c.post("/v1/foundry/enroll", json={"code": code, "hostname": "PC"})
    assert r.status_code == 200, r.text
    slot_code = r.json()["studio"]["code"]
    svc.machines.mint("else", 30)
    if how == "revoke":
        assert c.post("/admin/api/machines/lost-pc/revoke", headers=H).status_code == 200
    else:
        assert c.delete("/admin/api/machines/lost-pc", headers=H).status_code == 200
    r = c.post("/v1/foundry/enroll", json={"code": slot_code, "hostname": "PC"})
    assert r.status_code in (400, 401, 403, 404, 410), r.text
    assert not [x for x in svc.config_store.config.clients if x.name == "lost-pc-studio"]
    assert svc.machines.get("else")["code_hash"]


@pytest.mark.parametrize("how", ["off", "delete", "moved", "moved_on_clients", "rotated", "scope",
                                 "restored_without", "restored_other_value"])
def test_a_key_turned_off_or_given_away_ends_the_same_things(menv, how):  # noqa: F811
    """On Clients & Keys and by a change of owner, not only by Revoke."""
    svc, key = _workstation(menv)
    c = menv["c"]
    if how == "off":
        r = c.patch(f"/admin/api/setup/clients/{key}", headers=H, json={"enabled": False})
    elif how == "delete":
        r = c.delete(f"/admin/api/setup/clients/{key}", headers=H)
    elif how == "moved":
        _son(menv)
        r = c.post("/admin/api/owners", headers=H, json={"kind": "client", "name": key,
                                                         "owner": "son"})
    elif how == "rotated":
        r = c.post(f"/admin/api/setup/clients/{key}/rotate", headers=H)
    elif how == "scope":
        r = c.patch(f"/admin/api/setup/clients/{key}", headers=H, json={"scopes": ["inference"]})
    elif how.startswith("restored"):
        # an older version of the config put back: without this key, or with another value of it
        def older(raw):
            mine = next(x for x in raw["clients"] if x["name"] == key)
            if how == "restored_without":
                raw["clients"].remove(mine)
            else:
                mine["key_hash"] = "sha256:" + "0" * 64
        svc.config_store.save(older)
        r = c.get("/admin/api/setup/clients", headers=H)
    else:                       # the owner field on Clients & Keys: an admin's key to a user
        _son(menv)
        r = c.patch(f"/admin/api/setup/clients/{key}", headers=H, json={"owner": "son"})
    assert r.status_code == 200, r.text
    left = _left(svc, "lost-pc", key)
    assert (left["sessions"], left["claims"], left["ssh"]) == ([], [], [])


def test_a_change_that_takes_nothing_away_ends_nothing(menv):            # noqa: F811
    svc, key = _workstation(menv)
    c = menv["c"]
    for body in ({"note": "x"}, {"personas": []}, {"scopes": ["orchestration", "inference",
                                                              "telemetry"]}):
        assert c.patch(f"/admin/api/setup/clients/{key}", headers=H, json=body).status_code == 200
    left = _left(svc, "lost-pc", key)
    assert left["claims"] and left["ssh"]


def test_a_key_with_fewer_projects_loses_its_hold_on_the_others(menv):   # noqa: F811
    svc, key = _workstation(menv)
    c = menv["c"]
    for projects, holds in ((["animaluprising", "other"], ["animaluprising"]), (["other"], [])):
        r = c.patch(f"/admin/api/setup/clients/{key}", headers=H, json={"projects": projects})
        assert r.status_code == 200, r.text
        left = _left(svc, "lost-pc", key)
        assert left["claims"] == holds and left["ssh"]


def test_a_demoted_first_admins_unowned_keys_end_too(menv):              # noqa: F811
    """A key nobody was given acts for the first admin."""
    svc, key = _workstation(menv)
    c = menv["c"]
    assert c.post("/admin/api/users", headers=H, json={"name": "boss", "role": "admin",
                                                        "password": PW}).status_code == 200
    from foundry_router.owners import first_admin
    first = first_admin(svc)
    assert first != "boss"
    r = c.post("/admin/api/users", headers=H, json={"name": first, "role": "user"})
    if r.status_code != 200:                 # the signed-in admin cannot demote itself
        svc.db.execute("UPDATE users SET created_ts=0 WHERE name='boss'")
        assert first_admin(svc) == "boss" and _left(svc, "lost-pc", key)["ssh"]
        r = c.post("/admin/api/users", headers=H, json={"name": "boss", "role": "user"})
    assert r.status_code == 200, r.text
    left = _left(svc, "lost-pc", key)
    assert (left["sessions"], left["claims"], left["ssh"]) == ([], [], [])


def test_an_admin_made_a_user_keeps_no_admin_keys_access(menv):  # noqa: F811
    """v0.181.371: a key of an admin who becomes a user (or is turned off) keeps no session,
    hold or ssh key that every slot host trusts: a user's key never gives one."""
    svc, key = _workstation(menv)
    c = menv["c"]
    r = c.post("/admin/api/users", headers=H, json={"name": "boss", "role": "admin",
                                                     "password": PW})
    assert r.status_code == 200, r.text

    def own(raw):
        for x in raw.get("clients") or []:
            if x.get("name") == key:
                x["owner"] = "boss"
    svc.config_store.save(own)                 # another admin's now: given again at its next start
    assert not _left(svc, "lost-pc", key)["ssh"]
    _give(svc, "lost-pc", key)
    assert _left(svc, "lost-pc", key)["ssh"]                      # an admin's: still given
    r = c.post("/admin/api/users", headers=H, json={"name": "boss", "role": "user"})
    assert r.status_code == 200, r.text
    left = _left(svc, "lost-pc", key)
    assert (left["sessions"], left["claims"], left["ssh"]) == ([], [], [])
